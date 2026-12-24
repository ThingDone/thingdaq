#include "acquisition_controller.h"

#if defined(__IMXRT1062__)
#define THINGDAQ_ACQUISITION_COLD_CODE(section_name) \
  __attribute__((section(section_name), noinline, noipa, used))
#else
#define THINGDAQ_ACQUISITION_COLD_CODE(section_name)
#endif

namespace thingdaq::acquisition {
namespace {

constexpr std::uint8_t streamBit(protocol_v1::StreamMask stream) {
  return static_cast<std::uint8_t>(stream);
}

constexpr bool includesAdc(Profile profile) {
  return profile == Profile::kAdc || profile == Profile::kCombined;
}

constexpr bool includesGpio(Profile profile) {
  return profile == Profile::kGpio || profile == Profile::kCombined;
}

constexpr bool usesAuxInput(
    const protocol::Configuration &configuration) {
  return configuration.aux_bank_mode ==
         protocol_v2::AuxBankMode::kInput;
}

constexpr bool usesLegacySchedule(
    const protocol::Configuration &configuration) {
  return configuration.protocol_version == protocol_v1::kProtocolVersion &&
         configuration.aux_bank_mode ==
             protocol_v2::kDefaultAuxBankMode &&
         configuration.rate_profile ==
             protocol_v2::kDefaultRateProfile;
}

constexpr std::uint32_t adcPairsPerBuffer(
    const protocol::Configuration &configuration) {
  if (configuration.protocol_version == protocol_v3::kProtocolVersion)
    return stream_layout::kV3AdcPairs;
  return static_cast<std::uint32_t>(
      usesAuxInput(configuration)
          ? (configuration.legacy_v2 ? protocol_v2::kInputAdcPairsPerFrame
                                     : rate_profile::kInputAdcPairsPerFrame)
          : protocol_v2::kDisabledAdcPairsPerFrame);
}

void addConflict(Audit &audit, Conflict conflict) {
  audit.conflict_flags |= conflictBit(conflict);
}

// The rejected epoch never enters a packer. Release completed leases through
// the normal cache/ownership boundary, with at most one ring per visit.
template <typename Capture>
bool discardRejected(Capture &capture, std::size_t limit) {
  for (std::size_t i = 0U; i < limit; ++i) {
    const auto ready = capture.acquireReady();
    if (!ready.ok()) break;
    if (capture.release(ready.handle) != decltype(ready.status)::kOk) {
      return false;
    }
  }
  return capture.rawSnapshot().quiescent;
}

template <typename Capture, typename Stop>
bool verifiedStop(Capture &capture, const Stop &stop) {
  // Rollback calls STOP only for an owned preparation. An idle ring alone
  // cannot prove the previous hardware teardown succeeded.
  if (!stop.ok()) return false;
  const auto state = capture.rawSnapshot();
  return !state.running && !state.hardware_prepared;
}

}  // namespace

THINGDAQ_ACQUISITION_COLD_CODE(".flashmem.acquisition.layout")
stream_layout::Result Controller::runLayout(
    const protocol::Configuration &configuration) {
  if (configuration.protocol_version == protocol_v3::kProtocolVersion)
    return stream_layout::publicV3(configuration.public_settings);
  // Direct legacy callers bypass the release parser's fixed-rate check.
  if (input_experiment::kReleaseFixed1MHz &&
      profileFor(configuration) == Profile::kCombined && !usesAuxInput(configuration) &&
      configuration.rate_profile == protocol_v2::RateProfile::kAdc1mhzGpio4mhz) {
    return {stream_layout::Status::kUnsupportedRatePair};
  }
  if (usesLegacySchedule(configuration)) {
    stream_layout::Result result{};
    result.layout = stream_layout::legacy();
    result.status = stream_layout::Status::kOk;
    return result;
  }
  return stream_layout::experimental(configuration.aux_bank_mode,
                                     configuration.rate_profile,
                                     configuration.legacy_v2);
}

THINGDAQ_ACQUISITION_COLD_CODE(".flashmem.acquisition.initialize")
protocol::AdcInitializationMetadata Controller::initialize(carrier::Reader reader) {
  carrier_reader_ = reader;
  protocol::AdcInitializationMetadata metadata{};
  bool converters_ready = false;
  if (adc_initializer_ != nullptr) {
    const adc::Snapshot &snapshot = adc_initializer_->initialize();
    metadata = adc::protocolMetadata(snapshot);
    converters_ready = snapshot.ready();
  }
  if (adc_trigger_scheduler_ != nullptr) {
    const adc_trigger::Snapshot &trigger_snapshot =
        adc_trigger_scheduler_->initialize(converters_ready);
    metadata.trigger = adc_trigger::protocolMetadata(trigger_snapshot);
  }
  return metadata;
}

void Controller::addStaticContractConflicts(Audit &audit) {
  if (!audit.contract.pins) {
    addConflict(audit, Conflict::kPinContract);
  }
  if (!audit.contract.pit) {
    addConflict(audit, Conflict::kPitContract);
  }
  if (!audit.contract.xbar) {
    addConflict(audit, Conflict::kXbarContract);
  }
  if (!audit.contract.adc_etc) {
    addConflict(audit, Conflict::kAdcEtcContract);
  }
  if (!audit.contract.edma) {
    addConflict(audit, Conflict::kEdmaContract);
  }
  if (!audit.contract.irq_priorities) {
    addConflict(audit, Conflict::kIrqPriorityContract);
  }
  if (!audit.contract.dma_memory) {
    addConflict(audit, Conflict::kDmaMemoryContract);
  }
  if (!audit.contract.cache_regions) {
    addConflict(audit, Conflict::kCacheRegionContract);
  }
}

THINGDAQ_ACQUISITION_COLD_CODE(
    ".flashmem.acquisition.configuration_validation")
bool Controller::completeConfigurationValid(
    const protocol::Configuration &configuration) {
  if (configuration.protocol_version == protocol_v3::kProtocolVersion) {
    const auto expected = protocol::publicConfiguration(configuration.public_settings);
    if (configuration.legacy_v2 || configuration.stream_mask != expected.stream_mask ||
        configuration.source != expected.source || configuration.aux_bank_mode != expected.aux_bank_mode ||
        configuration.rate_profile != expected.rate_profile ||
        configuration.data_checksum_algorithm != expected.data_checksum_algorithm)
      return false;
  }
  const Profile profile = profileFor(configuration);
  const stream_layout::Result layout = runLayout(configuration);
  const std::uint32_t maximum_frame_bytes =
      layout.layout.streams[0].frame_bytes >
              layout.layout.streams[1].frame_bytes
          ? layout.layout.streams[0].frame_bytes
          : layout.layout.streams[1].frame_bytes;
  return (profile == Profile::kAdc || profile == Profile::kGpio ||
          profile == Profile::kCombined) &&
         layout.ok() &&
         configuration.data_frame_bytes == maximum_frame_bytes + layout.layout.prefixBytes() &&
         protocol::isSupportedChecksum(
             configuration.data_checksum_algorithm);
}

THINGDAQ_ACQUISITION_COLD_CODE(".flashmem.acquisition.inspect")
Audit Controller::inspect(const protocol::Configuration &configuration,
                          std::uint32_t epoch) {
  Audit audit{};
  audit.profile = profileFor(configuration);
  addStaticContractConflicts(audit);
  if (audit.profile == Profile::kNone || audit.profile == Profile::kInvalid) {
    addConflict(audit, Conflict::kInvalidProfile);
    return audit;
  }
  if (!completeConfigurationValid(configuration)) {
    addConflict(audit, Conflict::kInvalidConfiguration);
    return audit;
  }
  if (epoch == 0U) {
    addConflict(audit, Conflict::kInvalidRunId);
    return audit;
  }
  if (physical_run_active_ || physical_drain_pending_ ||
      physical_start_pending_) {
    addConflict(audit, Conflict::kControllerBusy);
  }

  // No carrier reader means observation is unsupported. A known lockout
  // applies to both hardware GPIO widths, including combined ADC + GPIO.
  if (includesGpio(audit.profile) && carrier_reader_ != nullptr &&
      configuration.protocol_version == protocol_v3::kProtocolVersion) {
    const auto carrier = carrier_reader_();
    if (carrier.path == protocol_v3::CarrierPath::kUnavailable ||
        carrier.fault != protocol_v3::CarrierFault::kNone) {
      addConflict(audit, Conflict::kCarrierUnavailable);
      return audit;
    }
  }
  const bool auxiliary = usesAuxInput(configuration);
  if ((!usesLegacySchedule(configuration) && rate_scheduler_ == nullptr) ||
      (rate_scheduler_ != nullptr &&
       (rate_scheduler_->faulted() ||
        rate_scheduler_->transactionActive()))) {
    addConflict(audit, Conflict::kRateSchedulerUnavailable);
  }

  if (includesAdc(audit.profile)) {
    if (adc_trigger_scheduler_ == nullptr || adc_capture_ == nullptr ||
        adc_packer_ == nullptr) {
      addConflict(audit, Conflict::kAdcComponentsMissing);
    } else {
      const adc_trigger::Snapshot &trigger =
          adc_trigger_scheduler_->snapshot();
      if (!trigger.ready()) {
        addConflict(audit, Conflict::kAdcTriggerUnavailable);
      }
      if (adc_trigger_scheduler_->running()) {
        addConflict(audit, Conflict::kAdcTriggerRunning);
      }
      if (!adc_packer_->readyForStart()) {
        addConflict(audit, Conflict::kAdcPackerBusy);
      }
      audit.adc_capture_status = adc_capture_->inspectStart(
          epoch, adcPairsPerBuffer(configuration));
      audit.adc_inspected = true;
      if (audit.adc_capture_status != adc_capture::StartStatus::kOk) {
        addConflict(audit, Conflict::kAdcCaptureUnavailable);
      }
    }
  }

  if (includesGpio(audit.profile)) {
    if (auxiliary) {
      if (aux_gpio_capture_ == nullptr || aux_gpio_packer_ == nullptr) {
        addConflict(audit, Conflict::kAuxGpioComponentsMissing);
      } else {
        if (!aux_gpio_packer_->readyForStart()) {
          addConflict(audit, Conflict::kAuxGpioPackerBusy);
        }
        audit.aux_gpio_capture_status =
            aux_gpio_capture_->inspectStart(epoch,
                                            configuration.rate_profile, runLayout(configuration).layout.streams[1].item_count);
        audit.aux_gpio_inspected = true;
        if (audit.aux_gpio_capture_status !=
            gpio_join::StartStatus::kOk) {
          addConflict(audit, Conflict::kAuxGpioCaptureUnavailable);
        }
      }
    } else if (gpio_capture_ == nullptr || gpio_packer_ == nullptr) {
      addConflict(audit, Conflict::kGpioComponentsMissing);
    } else {
      if (!gpio_packer_->readyForStart()) {
        addConflict(audit, Conflict::kGpioPackerBusy);
      }
      audit.gpio_capture_status =
#if THINGDAQ_FLEXIO4
          runLayout(configuration).layout.gpio4()
              ? gpio_capture_->inspectGpio4(configuration.rate_profile)
              : gpio_capture_->inspectStart(configuration.rate_profile);
#else
          gpio_capture_->inspectStart(configuration.rate_profile);
#endif
      audit.gpio_inspected = true;
      if (audit.gpio_capture_status != gpio_capture::StartStatus::kOk) {
        addConflict(audit, Conflict::kGpioCaptureUnavailable);
      }
    }
  }
  return audit;
}

THINGDAQ_ACQUISITION_COLD_CODE(".flashmem.acquisition.readiness")
bool Controller::readyForStart(
    const protocol::Configuration &configuration, std::uint32_t epoch) {
  const Audit audit = inspect(configuration, epoch);
  if (audit.adc_inspected &&
      audit.adc_capture_status == adc_capture::StartStatus::kResourceBusy) {
    statistics_.recordAdcResourceConflict();
  }
  if (audit.gpio_inspected &&
      audit.gpio_capture_status == gpio_capture::StartStatus::kResourceBusy) {
    statistics_.recordGpioResourceConflict();
  }
  if (audit.aux_gpio_inspected &&
      audit.aux_gpio_capture_status ==
          gpio_join::StartStatus::kResourceBusy) {
    statistics_.recordGpioResourceConflict();
  }
  return audit.ready();
}

THINGDAQ_ACQUISITION_COLD_CODE(".flashmem.acquisition.quiescence")
bool Controller::quiescent() const {
  if (physical_run_active_ || physical_drain_pending_ ||
      physical_start_pending_) {
    return false;
  }
  if (gpio_packer_ != nullptr && !gpio_packer_->readyForStart()) {
    return false;
  }
  if (gpio_capture_ != nullptr && !gpio_capture_->rawSnapshot().quiescent) {
    return false;
  }
  if (aux_gpio_packer_ != nullptr && !aux_gpio_packer_->readyForStart()) {
    return false;
  }
  if (aux_gpio_capture_ != nullptr &&
      !aux_gpio_capture_->rawSnapshot().quiescent) {
    return false;
  }
  if (adc_trigger_scheduler_ != nullptr &&
      (adc_trigger_scheduler_->running() ||
       adc_trigger_scheduler_->cleanupPending())) {
    return false;
  }
  if (adc_packer_ != nullptr && !adc_packer_->readyForStart()) {
    return false;
  }
  return adc_capture_ == nullptr || adc_capture_->rawSnapshot().quiescent;
}

THINGDAQ_ACQUISITION_COLD_CODE(".flashmem.acquisition.start")
bool Controller::start(const protocol::Configuration &configuration,
                       std::uint32_t run_id, std::uint64_t epoch_ticks,
                       Report &report) {
  const Profile profile = profileFor(configuration);
  report.run_id = run_id;
  report.epoch_ticks = epoch_ticks;
  if (physical_start_pending_) {
    // A duplicate admission must not close the retained packet reservation.
    report.internal_error = true;
    report.physical_drain_pending = physical_drain_pending_;
    return false;
  }
  if (!readyForStart(configuration, run_id)) {
    report.internal_error = true;
    report.packet_stop = packet_pipeline_.stopProduction();
    report.packet_production_stopped = true;
    return false;
  }

  if (!packet_pipeline_.acceptingFrames() ||
      packet_pipeline_.runId() != run_id ||
      packet_pipeline_.checksumAlgorithm() !=
          configuration.data_checksum_algorithm ||
      packet_pipeline_.enabledStreamMask() != configuration.stream_mask ||
      !runLayout(configuration).ok() ||
      packet_pipeline_.layout() != runLayout(configuration).layout) {
    report.internal_error = true;
    report.packet_stop = packet_pipeline_.stopProduction();
    report.packet_production_stopped = true;
    return false;
  }

  // This reservation is committed before the first packer/cache/register
  // mutation. It keeps the one run ID and one 8 MHz epoch indivisible across
  // both source paths, including every rollback branch.
  physical_stream_mask_ = configuration.stream_mask;
  physical_run_id_ = run_id;
  physical_epoch_ticks_ = epoch_ticks;
  physical_aux_bank_mode_ = configuration.aux_bank_mode;
  physical_rate_profile_ = configuration.rate_profile;
  physical_start_pending_ = true;

  // The FlexIO2 owner alone programs its clock. Never apply a PIT schedule here.
  if (rate_scheduler_ != nullptr && !(THINGDAQ_FLEXIO4 && packet_pipeline_.layout().gpio4())) {
    previous_rate_profile_ =
        rate_scheduler_->configured()
            ? rate_scheduler_->selected().profile
            : protocol_v2::kDefaultRateProfile;
    const variable_rate::ConfigureResult configured =
        rate_scheduler_->configure(configuration.rate_profile);
    report.rate_configure_status = configured.status;
    report.rate_configured = configured.ok();
    start_ownership_.rate = configured.ok() || rate_scheduler_->faulted();
    if (!configured.ok()) {
      rollbackStart(report);
      return false;
    }
  }

  if (includesAdc(profile)) {
    report.adc_packer_start_status = adc_packer_->startRun(
        run_id, configuration.data_checksum_algorithm, packet_pipeline_,
        epoch_ticks);
    report.adc_packer_started =
        report.adc_packer_start_status == adc_packer::OperationStatus::kOk;
    if (!report.adc_packer_started) {
      statistics_.recordAdcStartError();
      rollbackStart(report);
      return false;
    }
    start_ownership_.adc_packer = true;
  }

  if (includesGpio(profile)) {
    if (usesAuxInput(configuration)) {
      report.aux_gpio_packer_start_status = aux_gpio_packer_->startRun(
          run_id, configuration.data_checksum_algorithm,
          configuration.rate_profile, packet_pipeline_, epoch_ticks);
      report.aux_gpio_packer_started =
          report.aux_gpio_packer_start_status ==
          gpio_aux_packer::OperationStatus::kOk;
    } else {
      report.gpio_packer_start_status = gpio_packer_->startRun(
          run_id, configuration.data_checksum_algorithm, packet_pipeline_,
          epoch_ticks);
      report.gpio_packer_started =
          report.gpio_packer_start_status ==
          gpio_packer::OperationStatus::kOk;
    }
    if ((!usesAuxInput(configuration) && !report.gpio_packer_started) ||
        (usesAuxInput(configuration) &&
         !report.aux_gpio_packer_started)) {
      statistics_.recordGpioStartError();
      rollbackStart(report);
      return false;
    }
    start_ownership_.gpio_packer = true;
  }

  if (includesAdc(profile)) {
    adc_capture_->setLegacyV2Mode(configuration.legacy_v2);
    adc_capture_->setPublicV3Mode(
        configuration.protocol_version == protocol_v3::kProtocolVersion);
    adc_capture_->setAuxInputMode(usesAuxInput(configuration));
    report.adc_capture_start_status = adc_capture_->prepare(
        run_id, adcPairsPerBuffer(configuration));
    report.adc_capture_prepared =
        report.adc_capture_start_status == adc_capture::StartStatus::kOk;
    if (!report.adc_capture_prepared) {
      if (report.adc_capture_start_status ==
          adc_capture::StartStatus::kResourceBusy) {
        statistics_.recordAdcResourceConflict();
      } else {
        statistics_.recordAdcStartError();
      }
      rollbackStart(report);
      return false;
    }
    start_ownership_.adc = CaptureOwner::kPrepared;
  }

  if (includesGpio(profile)) {
    if (usesAuxInput(configuration)) {
      report.aux_gpio_capture_start_status =
          profile == Profile::kCombined
              ? aux_gpio_capture_->prepare(run_id,
                                           configuration.rate_profile, runLayout(configuration).layout.streams[1].item_count)
              : aux_gpio_capture_->start(run_id,
                                         configuration.rate_profile, runLayout(configuration).layout.streams[1].item_count);
      report.aux_gpio_capture_prepared =
          report.aux_gpio_capture_start_status ==
          gpio_join::StartStatus::kOk;
      report.aux_gpio_capture_started =
          profile == Profile::kGpio &&
          report.aux_gpio_capture_prepared;
    } else {
      report.gpio_capture_start_status =
          profile == Profile::kCombined
              ? gpio_capture_->prepare(configuration.rate_profile)
#if THINGDAQ_GPIO4_PACKED
              : runLayout(configuration).layout.gpio4()
                  ? gpio_capture_->startGpio4(configuration.rate_profile)
#endif
              : gpio_capture_->start(configuration.rate_profile);
      report.gpio_capture_prepared =
          report.gpio_capture_start_status ==
          gpio_capture::StartStatus::kOk;
      report.gpio_capture_started =
          profile == Profile::kGpio && report.gpio_capture_prepared;
    }
    const bool gpio_prepared =
        usesAuxInput(configuration) ? report.aux_gpio_capture_prepared
                                    : report.gpio_capture_prepared;
    if (!gpio_prepared) {
      // A failed post-enable check can itself need another shutdown attempt.
      const bool retained = usesAuxInput(configuration)
          ? report.aux_gpio_capture_start_status == gpio_join::StartStatus::kHardwareError &&
                aux_gpio_capture_->rawSnapshot().hardware_prepared
          : report.gpio_capture_start_status == gpio_capture::StartStatus::kHardwareError &&
                gpio_capture_->rawSnapshot().hardware_prepared;
      if (retained) start_ownership_.gpio = CaptureOwner::kPrepared;
      const bool resource_busy =
          usesAuxInput(configuration)
              ? report.aux_gpio_capture_start_status ==
                    gpio_join::StartStatus::kResourceBusy
              : report.gpio_capture_start_status ==
                    gpio_capture::StartStatus::kResourceBusy;
      if (resource_busy) {
        statistics_.recordGpioResourceConflict();
      } else {
        statistics_.recordGpioStartError();
      }
      rollbackStart(report);
      return false;
    }
    start_ownership_.gpio = CaptureOwner::kPrepared;
  }

  // The ADC scheduler is the sole common-clock owner in combined mode. GPIO
  // DMA is already request-enabled, but PIT0 remains stopped until arm().
  if (includesAdc(profile)) {
    report.adc_trigger_armed = adc_trigger_scheduler_->arm();
    if (!report.adc_trigger_armed) {
      start_ownership_.trigger = adc_trigger_scheduler_->cleanupPending();
      statistics_.recordAdcStartError();
      rollbackStart(report);
      return false;
    }
    if (profile == Profile::kCombined) {
      if (usesAuxInput(configuration)) {
        report.aux_gpio_capture_started = true;
      } else {
        report.gpio_capture_started = true;
      }
    }
  }

  start_ownership_ = {};
  physical_start_pending_ = false;
  physical_run_active_ = true;
  physical_drain_pending_ = false;
  return true;
}

THINGDAQ_ACQUISITION_COLD_CODE(".flashmem.acquisition.rollback")
void Controller::rollbackStart(Report &report) {
  report.internal_error = true;
  physical_drain_pending_ = true;
  report.physical_drain_pending = true;
  if (start_ownership_.gpio == CaptureOwner::kPrepared) {
    if (physical_aux_bank_mode_ == protocol_v2::AuxBankMode::kInput) {
      aux_gpio_capture_->disableInputs();
    } else {
      gpio_capture_->disableInputs();
    }
  }
  // arm() already made one bounded STOP attempt. Leave further attempts to
  // foreground service, keeping DMA and the packet reservation intact.
  if (!start_ownership_.trigger) {
    (void)serviceRollback(report);
  }
}

THINGDAQ_ACQUISITION_COLD_CODE(".flashmem.acquisition.rollback_service")
bool Controller::serviceRollback(Report &report) {
  auto &owned = start_ownership_;
  report.physical_drain_pending = true;
  if (owned.trigger) {
    report.adc_trigger_stopped = adc_trigger_scheduler_->stop();
    if (!report.adc_trigger_stopped) return false;
    owned.trigger = false;
  }

  const bool auxiliary = physical_aux_bank_mode_ == protocol_v2::AuxBankMode::kInput;
  if (owned.gpio == CaptureOwner::kPrepared) {
    if (auxiliary) {
      report.aux_gpio_capture_stop = aux_gpio_capture_->stopAfterTriggers(
          gpio_join::StopReason::kRollback);
      if (!verifiedStop(*aux_gpio_capture_, report.aux_gpio_capture_stop)) return false;
      report.aux_gpio_capture_stopped = true;
    } else {
      report.gpio_capture_stop = gpio_capture_->stopAfterTriggers();
      if (!verifiedStop(*gpio_capture_, report.gpio_capture_stop)) return false;
      report.gpio_capture_stopped = true;
    }
    owned.gpio = CaptureOwner::kStopped;
  }
  if (owned.adc == CaptureOwner::kPrepared) {
    report.adc_capture_stop = adc_capture_->stopAfterTriggers();
    if (!verifiedStop(*adc_capture_, report.adc_capture_stop)) return false;
    report.adc_capture_stopped = true;
    owned.adc = CaptureOwner::kStopped;
  }

  if (owned.gpio == CaptureOwner::kStopped) {
    if (auxiliary) {
      (void)aux_gpio_capture_->serviceOwnership();
      if (!discardRejected(*aux_gpio_capture_, gpio_join::kRingDepth)) return false;
    } else if (!discardRejected(*gpio_capture_, board::kGpioRawDmaRingDepth)) {
      return false;
    }
    owned.gpio = CaptureOwner::kNone;
  }
  if (owned.adc == CaptureOwner::kStopped) {
    (void)adc_capture_->serviceOwnership();
    if (!discardRejected(*adc_capture_, board::kAdcDmaRingDepth)) return false;
    owned.adc = CaptureOwner::kNone;
  }
  if (owned.gpio_packer) {
    if (auxiliary) {
      aux_gpio_packer_->cancelStart();
      report.aux_gpio_packer_stopped = true;
    } else {
      report.gpio_packer_stop = gpio_packer_->cancelStart();
      report.gpio_packer_stopped = true;
    }
    owned.gpio_packer = false;
  }
  if (owned.adc_packer) {
    report.adc_packer_stop = adc_packer_->cancelStart();
    report.adc_packer_stopped = true;
    owned.adc_packer = false;
  }
  if (owned.rate) {
    // A failed transaction rollback invalidated the selected schedule.
    // Keep the packet reservation until reset, without re-entering configure.
    report.rate_restored = !rate_scheduler_->faulted() &&
                           rate_scheduler_->configure(previous_rate_profile_).ok();
    if (!report.rate_restored) {
      if (rate_scheduler_->faulted()) report.internal_error = true;
      return false;
    }
    owned.rate = false;
  }
  report.packet_stop = packet_pipeline_.stopProduction();
  report.packet_production_stopped = true;
  if (!packet_pipeline_.readyForStart()) return false;
  clearRunState();
  report.physical_drain_pending = false;
  return true;
}

THINGDAQ_ACQUISITION_COLD_CODE(".flashmem.acquisition.adc_stop")
bool Controller::stopAdcPath(Report &report) {
  bool stop_error = false;
  report.adc_capture_boundary_stopped =
      adc_capture_->stopAtBoundaryBeforeTriggers();
  if (!report.adc_capture_boundary_stopped) {
    stop_error = true;
    report.internal_error = true;
  }

  report.adc_trigger_stopped = adc_trigger_scheduler_->stop();
  if (!report.adc_trigger_stopped) {
    statistics_.recordAdcStopError();
    report.internal_error = true;
    return false;
  }

  report.adc_capture_stop = adc_capture_->stopAfterTriggers();
  report.adc_capture_stopped = true;
  if (report.adc_capture_stop.status != adc_capture::OperationStatus::kOk &&
      report.adc_capture_stop.status !=
          adc_capture::OperationStatus::kNotRunning) {
    stop_error = true;
    report.internal_error = true;
  }
  if (stop_error) {
    statistics_.recordAdcStopError();
  }
  return true;
}

THINGDAQ_ACQUISITION_COLD_CODE(".flashmem.acquisition.gpio_stop")
bool Controller::stopGpioPath(Report &report, bool standalone) {
  // Each lambda instance would get its own COMDAT .text section, which the
  // Teensy linker places in ITCM. Inline both into this cold flash caller.
  const auto finish = [&](auto &capture, auto &result,
                          bool &stopped) __attribute__((always_inline)) {
    result = standalone ? capture.stop() : capture.stopAfterTriggers();
    if (!result.ok() && result.status != decltype(result.status)::kNotRunning) {
      statistics_.recordGpioStopError();
      report.internal_error = true;
      // A missed standalone boundary can still have a verified shutdown.
      if (capture.rawSnapshot().hardware_prepared) return false;
    }
    stopped = true;
    return true;
  };
  if (physical_aux_bank_mode_ == protocol_v2::AuxBankMode::kInput) {
    return finish(*aux_gpio_capture_, report.aux_gpio_capture_stop,
                  report.aux_gpio_capture_stopped);
  }
  return finish(*gpio_capture_, report.gpio_capture_stop, report.gpio_capture_stopped);
}

THINGDAQ_ACQUISITION_COLD_CODE(".flashmem.acquisition.combined_stop")
bool Controller::stopCombinedPaths(Report &report) {
  // PIT0 is the source for GPIO eDMA and chained PIT1. Disable that source and
  // both ADC_ETC queues before quiescing any of the three DMA channels.
  report.adc_trigger_stopped = adc_trigger_scheduler_->stop();
  if (!report.adc_trigger_stopped) {
    statistics_.recordAdcStopError();
    report.internal_error = true;
    return false;
  }

  if (!stopGpioPath(report, false)) return false;

  report.adc_capture_stop = adc_capture_->stopAfterTriggers();
  report.adc_capture_stopped = true;
  if (report.adc_capture_stop.status != adc_capture::OperationStatus::kOk &&
      report.adc_capture_stop.status !=
          adc_capture::OperationStatus::kNotRunning) {
    statistics_.recordAdcStopError();
    report.internal_error = true;
  }
  return true;
}

THINGDAQ_ACQUISITION_COLD_CODE(".flashmem.acquisition.stop")
bool Controller::stop(Report &report) {
  report.run_id = physical_run_id_;
  report.epoch_ticks = physical_epoch_ticks_;
  if (rollbackPending()) {
    return serviceRollback(report);
  }
  if (!physical_run_active_) {
    report.physical_drain_pending = physical_drain_pending_;
    return true;
  }
  const std::uint8_t adc = streamBit(protocol_v1::StreamMask::kAdc);
  const std::uint8_t gpio = streamBit(protocol_v1::StreamMask::kGpio);
  if (physical_stream_mask_ == static_cast<std::uint8_t>(adc | gpio)) {
    if (!stopCombinedPaths(report)) {
      physical_drain_pending_ = true;
      report.physical_drain_pending = true;
      return false;
    }
  } else if (physical_stream_mask_ == adc) {
    if (!stopAdcPath(report)) {
      physical_drain_pending_ = true;
      report.physical_drain_pending = true;
      return false;
    }
  } else if (physical_stream_mask_ == gpio) {
    if (!stopGpioPath(report, true)) {
      physical_drain_pending_ = true;
      report.physical_drain_pending = true;
      return false;
    }
  } else {
    report.internal_error = true;
    return false;
  }
  physical_run_active_ = false;
  physical_drain_pending_ = true;
  report.physical_drain_pending = true;
  return true;
}

THINGDAQ_ACQUISITION_COLD_CODE(".flashmem.acquisition.adc_service")
void Controller::serviceAdcPath(Report &report, bool draining) {
  (void)adc_capture_->serviceOwnership();
  const std::size_t buffer_limit =
      draining ? board::kAdcDmaRingDepth : board::kAdcFramesPerLoop;
  report.adc_packer = adc_packer_->service(packet_pipeline_, buffer_limit);
}

THINGDAQ_ACQUISITION_COLD_CODE(".flashmem.acquisition.gpio_service")
void Controller::serviceGpioPath(Report &report, bool draining) {
  const std::size_t raw_limit =
      draining ? board::kGpioRawDmaRingDepth
               : board::kGpioRawBuffersPerLoop;
  if (physical_aux_bank_mode_ == protocol_v2::AuxBankMode::kInput) {
    (void)aux_gpio_capture_->serviceOwnership();
    report.aux_gpio_packer =
        aux_gpio_packer_->service(packet_pipeline_, raw_limit);
    return;
  }
  const std::size_t frame_limit =
      draining ? board::kGpioPackedRingDepth
               : board::kGpioPackedFramesPerLoop;
  report.gpio_packer = gpio_packer_->service(
      packet_pipeline_, raw_limit, frame_limit);
}

THINGDAQ_ACQUISITION_COLD_CODE(".flashmem.acquisition.adc_drain")
bool Controller::adcPathDrained(Report &report) {
  const adc_capture::Snapshot capture = adc_capture_->rawSnapshot();
  adc_packer::Snapshot packer = adc_packer_->snapshot(packet_pipeline_);
  if (capture.ready_depth == 0U && capture.reading_depth == 0U &&
      capture.discard_depth == 0U && packer.running) {
    report.adc_packer_stop =
        adc_packer_->stopProduction(packet_pipeline_, capture.progress);
    if (report.adc_packer_stop.pipeline_error) {
      report.adc_packer.pipeline_error = true;
      report.internal_error = true;
      return false;
    }
    report.adc_packer_stopped = true;
    packer = adc_packer_->snapshot(packet_pipeline_);
  }
  return capture.quiescent && packer.quiescent;
}

THINGDAQ_ACQUISITION_COLD_CODE(".flashmem.acquisition.gpio_drain")
bool Controller::gpioPathDrained(Report &report) {
  if (physical_aux_bank_mode_ == protocol_v2::AuxBankMode::kInput) {
    (void)aux_gpio_capture_->serviceOwnership();
    const gpio_join::Snapshot capture =
        aux_gpio_capture_->rawSnapshot();
    gpio_aux_packer::Snapshot packer =
        aux_gpio_packer_->snapshot(packet_pipeline_);
    if (capture.ready_depth == 0U && capture.reading_depth == 0U &&
        capture.discard_depth == 0U && packer.running) {
      if (!aux_gpio_packer_->stopProduction(
              packet_pipeline_, capture.progress.paired_major_loops)) {
        report.aux_gpio_packer.pipeline_error = true;
        report.internal_error = true;
        return false;
      }
      report.aux_gpio_packer_stopped = true;
      packer = aux_gpio_packer_->snapshot(packet_pipeline_);
    }
    return capture.quiescent && packer.quiescent;
  }
  const gpio_capture::Snapshot capture = gpio_capture_->rawSnapshot();
  gpio_packer::Snapshot packer = gpio_packer_->snapshot(packet_pipeline_);
  if (capture.ready_depth == 0U && capture.packing_depth == 0U &&
      packer.running) {
    report.gpio_packer_stop =
        gpio_packer_->stopProduction(capture.completed_samples);
    report.gpio_packer_stopped = true;
    packer = gpio_packer_->snapshot(packet_pipeline_);
  }
  if (!packer.running && !packer.quiescent) {
    report.gpio_packer = gpio_packer_->service(
        packet_pipeline_, 0U, board::kGpioPackedRingDepth);
    if (report.gpio_packer.pipeline_error) {
      report.internal_error = true;
    }
    packer = gpio_packer_->snapshot(packet_pipeline_);
  }
  return capture.quiescent && packer.quiescent;
}

THINGDAQ_ACQUISITION_COLD_CODE(".flashmem.acquisition.fault_check")
bool Controller::activePathFaulted() const {
  const std::uint8_t adc = streamBit(protocol_v1::StreamMask::kAdc);
  const std::uint8_t gpio = streamBit(protocol_v1::StreamMask::kGpio);
  return ((physical_stream_mask_ & adc) != 0U &&
          adc_capture_ != nullptr && adc_capture_->rawSnapshot().faulted) ||
         ((physical_stream_mask_ & gpio) != 0U &&
          ((physical_aux_bank_mode_ == protocol_v2::AuxBankMode::kInput &&
            aux_gpio_capture_ != nullptr &&
            aux_gpio_capture_->rawSnapshot().faulted) ||
           (physical_aux_bank_mode_ != protocol_v2::AuxBankMode::kInput &&
            gpio_capture_ != nullptr &&
            gpio_capture_->rawSnapshot().faulted)));
}

THINGDAQ_ACQUISITION_COLD_CODE(".flashmem.acquisition.clear")
void Controller::clearRunState() {
  physical_stream_mask_ = 0U;
  physical_run_id_ = 0U;
  physical_epoch_ticks_ = 0U;
  physical_aux_bank_mode_ = protocol_v2::kDefaultAuxBankMode;
  physical_rate_profile_ = protocol_v2::kDefaultRateProfile;
  previous_rate_profile_ = protocol_v2::kDefaultRateProfile;
  start_ownership_ = {};
  physical_run_active_ = false;
  physical_drain_pending_ = false;
  physical_start_pending_ = false;
}

THINGDAQ_ACQUISITION_COLD_CODE(".flashmem.acquisition.service")
void Controller::service(Report &report) {
  report.run_id = physical_run_id_;
  report.epoch_ticks = physical_epoch_ticks_;
  if (rollbackPending()) {
    (void)serviceRollback(report);
    return;
  }
  if (!physical_run_active_ && !physical_drain_pending_) {
    report.physical_drain_pending = false;
    return;
  }

  if (physical_run_active_ && activePathFaulted()) {
    report.physical_fault_detected = true;
    report.internal_error = true;
    if (!stop(report)) {
      report.physical_drain_pending = true;
      return;
    }
  } else if (physical_drain_pending_ && physical_run_active_) {
    if (!stop(report)) {
      report.physical_drain_pending = true;
      return;
    }
  }

  const std::uint8_t adc = streamBit(protocol_v1::StreamMask::kAdc);
  const std::uint8_t gpio = streamBit(protocol_v1::StreamMask::kGpio);
  const bool includes_adc = (physical_stream_mask_ & adc) != 0U;
  const bool includes_gpio = (physical_stream_mask_ & gpio) != 0U;
  if ((!includes_adc && !includes_gpio) ||
      (includes_adc && (adc_capture_ == nullptr || adc_packer_ == nullptr)) ||
      (includes_gpio &&
       ((physical_aux_bank_mode_ == protocol_v2::AuxBankMode::kInput &&
         (aux_gpio_capture_ == nullptr || aux_gpio_packer_ == nullptr)) ||
        (physical_aux_bank_mode_ != protocol_v2::AuxBankMode::kInput &&
         (gpio_capture_ == nullptr || gpio_packer_ == nullptr))))) {
    report.internal_error = true;
    report.physical_drain_pending = physical_drain_pending_;
    return;
  }

  if (includes_adc) {
    serviceAdcPath(report, physical_drain_pending_);
  }
  if (includes_gpio) {
    serviceGpioPath(report, physical_drain_pending_);
  }

  if (physical_run_active_ &&
      ((includes_adc &&
        (report.adc_packer.source_error || report.adc_packer.pipeline_error)) ||
       (includes_gpio &&
        ((physical_aux_bank_mode_ == protocol_v2::AuxBankMode::kInput &&
          (report.aux_gpio_packer.source_error ||
           report.aux_gpio_packer.pipeline_error)) ||
         (physical_aux_bank_mode_ != protocol_v2::AuxBankMode::kInput &&
          (report.gpio_packer.source_error ||
           report.gpio_packer.pipeline_error)))))) {
    report.physical_fault_detected = true;
    report.internal_error = true;
    if (!stop(report)) {
      report.physical_drain_pending = true;
      return;
    }
  }

  if (!physical_drain_pending_) {
    report.physical_drain_pending = false;
    return;
  }

  const bool adc_drained = !includes_adc || adcPathDrained(report);
  const bool gpio_drained = !includes_gpio || gpioPathDrained(report);
  if (adc_drained && gpio_drained) {
    report.packet_stop = packet_pipeline_.stopProduction();
    report.packet_production_stopped = true;
    clearRunState();
  }
  report.physical_drain_pending = physical_drain_pending_;
}

THINGDAQ_ACQUISITION_COLD_CODE(".flashmem.acquisition.statistics")
void Controller::publishStatistics(std::uint32_t run_id) {
  if (aux_gpio_packer_ != nullptr) {
    const gpio_aux_packer::Snapshot packed =
        aux_gpio_packer_->snapshot(packet_pipeline_);
    if (packed.run_id != 0U && packed.run_id == run_id) {
      if (aux_gpio_capture_ != nullptr) {
        const gpio_join::Snapshot capture =
            aux_gpio_capture_->rawSnapshot();
        const gpio_join::Progress &source = capture.progress;
        stats::AuxiliaryGpioCaptureProgress auxiliary{};
        auxiliary.bank_major_loops = source.bank_major_loops;
        auxiliary.bank_samples_captured = source.bank_samples_completed;
        auxiliary.bank_ring_overruns = source.bank_ring_overruns;
        auxiliary.bank_stale_completions = source.bank_stale_completions;
        auxiliary.paired_major_loops = source.paired_major_loops;
        auxiliary.buffers_completed = source.buffers_completed;
        auxiliary.buffers_acquired = source.buffers_acquired;
        auxiliary.buffers_released = source.buffers_released;
        auxiliary.samples_captured = source.sample_instants_captured;
        auxiliary.samples_joined = source.sample_instants_joined;
        auxiliary.samples_delivered = source.sample_instants_delivered;
        auxiliary.samples_lost = source.sample_instants_lost;
        auxiliary.raw_ring_overruns = source.raw_ring_overruns;
        auxiliary.generation_skew_events = source.generation_skew_events;
        auxiliary.generation_skew_samples = source.generation_skew_samples;
        auxiliary.canceled_generations = source.canceled_generations;
        auxiliary.cancellation_samples = source.cancellation_samples;
        auxiliary.stop_tail_samples = source.stop_tail_samples;
        auxiliary.timestamp_mismatches = source.timestamp_mismatches;
        auxiliary.count_mismatches = source.count_mismatches;
        auxiliary.destination_mismatches = source.destination_mismatches;
        auxiliary.schedule_exhaustions = source.schedule_exhaustions;
        auxiliary.stale_completions = source.stale_completions;
        auxiliary.cache_dma_discards = source.cache_dma_discards;
        auxiliary.cache_cpu_invalidations = source.cache_cpu_invalidations;
        auxiliary.hardware_errors = source.hardware_errors;
        auxiliary.invariant_errors = source.invariant_errors;
        auxiliary.resource_conflicts = capture.resource_conflicts;
        auxiliary.start_errors = capture.start_errors;
        auxiliary.stop_errors = capture.stop_errors;
        auxiliary.stale_dma_completions = capture.stale_dma_completions;
        auxiliary.ready_depth = capture.ready_depth;
        auxiliary.ready_high_water = source.ready_high_water;
        statistics_.publishAuxiliaryGpioCapture(auxiliary);

        // Preserve the fixed v1 STATUS prefix as logical GPIO-stage units.
        // In INPUT mode these are paired sample instants, never the sum of
        // the two physical bank reads.
        stats::GpioRawCaptureProgress logical{};
        logical.major_loops_completed = source.paired_major_loops;
        logical.buffers_completed = source.buffers_completed;
        logical.buffers_acquired = source.buffers_acquired;
        logical.buffers_released = source.buffers_released;
        logical.samples_captured = source.sample_instants_captured;
        logical.samples_delivered = source.sample_instants_delivered;
        logical.raw_ring_overruns = source.raw_ring_overruns;
        logical.samples_lost = source.sample_instants_lost;
        logical.stop_discarded_samples = source.stop_tail_samples;
        logical.cache_dma_discards = source.cache_dma_discards;
        logical.cache_cpu_invalidations = source.cache_cpu_invalidations;
        logical.ready_depth = capture.ready_depth;
        logical.ready_high_water = source.ready_high_water;
        logical.hardware_errors = source.hardware_errors;
        logical.invariant_errors = source.invariant_errors;
        logical.resource_conflicts = capture.resource_conflicts;
        logical.start_errors = capture.start_errors;
        logical.stop_errors = capture.stop_errors;
        logical.stale_dma_completions = capture.stale_dma_completions;
        statistics_.publishGpioRawCapture(logical);
      }
      statistics_.publishGpioPacker(packed.progress);
    }
  }

  if (gpio_packer_ != nullptr) {
    const gpio_packer::Snapshot packed =
        gpio_packer_->snapshot(packet_pipeline_);
    if (packed.run_id != 0U && packed.run_id == run_id) {
      if (gpio_capture_ != nullptr) {
        const gpio_capture::Snapshot capture =
            gpio_capture_->rawSnapshot();
        stats::GpioRawCaptureProgress raw = capture.progress;
        raw.ready_depth = capture.ready_depth;
        raw.invariant_errors = capture.invariant_errors;
        raw.resource_conflicts = capture.resource_conflicts;
        raw.start_errors = capture.start_errors;
        raw.stop_errors = capture.stop_errors;
        raw.stale_dma_completions = capture.stale_dma_completions;
        statistics_.publishGpioRawCapture(raw);
      }
      statistics_.publishGpioPacker(packed.progress);
    }
  }

  if (adc_packer_ == nullptr) {
    return;
  }
  const adc_packer::Snapshot packed =
      adc_packer_->snapshot(packet_pipeline_);
  if (packed.run_id == 0U || packed.run_id != run_id) {
    return;
  }
  if (adc_capture_ != nullptr) {
    const adc_capture::Snapshot capture = adc_capture_->rawSnapshot();
    const adc_capture::Progress &source = capture.progress;
    stats::AdcCaptureProgress raw{};
    raw.adc0_major_loops = source.channel_major_loops[0];
    raw.adc1_major_loops = source.channel_major_loops[1];
    raw.adc0_results = source.channel_results[0];
    raw.adc1_results = source.channel_results[1];
    raw.paired_major_loops = source.paired_major_loops;
    raw.buffers_completed = source.buffers_completed;
    raw.buffers_acquired = source.buffers_acquired;
    raw.buffers_released = source.buffers_released;
    raw.pairs_captured = source.pairs_captured;
    raw.pairs_delivered = source.pairs_delivered;
    raw.pairs_lost = source.pairs_lost;
    raw.stop_discarded_pairs = source.stop_discarded_pairs;
    raw.incomplete_conversions = source.incomplete_conversions;
    raw.overwritten_conversions = source.overwritten_conversions;
    raw.ring_overruns = source.ring_overruns;
    raw.incomplete_buffers = source.incomplete_buffers;
    raw.cache_dma_discards = source.cache_dma_discards;
    raw.cache_cpu_invalidations = source.cache_cpu_invalidations;
    raw.ready_depth = capture.ready_depth;
    raw.ready_high_water = source.ready_high_water;
    raw.adc_etc_error_events = source.adc_etc_error_events;
    raw.adc_etc_error_flags = source.adc_etc_error_flags;
    raw.dma_error_events = source.dma_error_events;
    raw.completion_mismatches = source.completion_mismatches;
    raw.destination_mismatches = source.destination_mismatches;
    raw.schedule_exhaustions = source.schedule_exhaustions;
    raw.invariant_errors = source.invariant_errors;
    raw.stale_completions = source.stale_completions;
    raw.resource_conflicts = capture.resource_conflicts;
    raw.start_errors = capture.start_errors;
    raw.stop_errors = capture.stop_errors;
    raw.stale_interrupts = capture.stale_interrupts;
    statistics_.publishAdcCapture(raw);
  }
  statistics_.publishAdcPacker(packed.progress);
}

#undef THINGDAQ_ACQUISITION_COLD_CODE

}  // namespace thingdaq::acquisition
