#include "firmware_runtime.h"
#include "deferred_codec.h"

#include <algorithm>

#if defined(__IMXRT1062__)
#define THINGDAQ_RUNTIME_COLD_CODE(section_name) \
  __attribute__((section(section_name), noinline, noipa, used))
#else
#define THINGDAQ_RUNTIME_COLD_CODE(section_name)
#endif

namespace thingdaq::runtime {
namespace {

std::uint32_t counterDelta(std::uint32_t current, std::uint32_t baseline) {
  return current - baseline;
}

}  // namespace

THINGDAQ_RUNTIME_COLD_CODE(".flashmem.runtime.construct")
FirmwareRuntime::FirmwareRuntime(usb::ByteStream &stream,
                  packet::PacketBufferStorage &packet_storage,
                  synthetic::TickClock &clock,
                  synthetic::Mode source_mode,
                  benchmark::Runner *checksum_benchmark,
                  gpio_clock::Runner *gpio_clock_diagnostic,
                  gpio_capture::HardwareCapture *gpio_capture,
                  gpio_packer::GpioBatchPacker *gpio_packer,
                  gpio_diagnostic::Runner *gpio_capture_diagnostic,
                  adc::Initializer *adc_initializer,
                  adc_trigger::Scheduler *adc_trigger_scheduler,
                  adc_capture::HardwareCapture *adc_capture,
                  adc_packer::AdcFramePacker *adc_packer,
                  variable_rate::Scheduler *rate_scheduler,
                  gpio_join::HardwareCapture *aux_gpio_capture,
                  gpio_aux_packer::AuxiliaryBatchPacker *aux_gpio_packer,
                  temperature::Reader temperature_reader,
                  health::Reader health_reader)
    : control_{},
        packet_pipeline_{packet_storage},
        synthetic_source_{source_mode},
        clock_(clock),
        transport_{stream, control_.statistics(), &packet_pipeline_},
        acquisition_controller_{
            control_.statistics(), packet_pipeline_, gpio_capture, gpio_packer,
            adc_initializer, adc_trigger_scheduler, adc_capture, adc_packer,
            rate_scheduler, aux_gpio_capture, aux_gpio_packer},
        checksum_benchmark_(checksum_benchmark),
        gpio_clock_diagnostic_(gpio_clock_diagnostic),
        gpio_capture_diagnostic_(gpio_capture_diagnostic),
        temperature_reader_(temperature_reader), health_reader_(health_reader) {}

THINGDAQ_RUNTIME_COLD_CODE(".flashmem.runtime.begin")
bool FirmwareRuntime::begin(std::uint32_t hardware_serial,
                            carrier::Reader carrier_reader) {
  return control_.completeBoot(hardware_serial,
                               acquisition_controller_.initialize(carrier_reader));
}

THINGDAQ_RUNTIME_COLD_CODE(".flashmem.runtime.query_readiness")
void FirmwareRuntime::populateQueryReadiness(const protocol::Request& request,
                                            control::DispatchReadiness& readiness) {
  if (protocol::isV3CarrierQuery(request)) {
    readiness.carrier_reader = acquisition_controller_.carrierReader();
    return;
  }
  if (request.protocol_version == protocol_v3::kProtocolVersion)
    readiness.pending_frames = static_cast<std::uint32_t>(packet_pipeline_.snapshot().pending_frames);
#if THINGDAQ_GPIO4_PACKED
  if (request.protocol_version == protocol_v3::kProtocolVersion &&
      static_cast<protocol_v3::CommandKind>(request.kind) == protocol_v3::CommandKind::kGetGpioCapture) {
    readiness.rollback_pending = acquisition_controller_.rollbackPending();
    if (readiness.rollback_pending || !packet_pipeline_.layout().gpio4()) return;
    publishPacketStatistics();
    const auto capture = control_.statistics().snapshot().gpio_raw_capture;
    if (capture.capture_root_hz) {
      auto &data = readiness.capture;
      data[6] = static_cast<std::uint8_t>(packet_pipeline_.layout().rate_profile);
      protocol::MutableByteView bytes{data.data(), data.size()};
      protocol::storeU32(bytes, 8, capture.capture_root_hz);
      protocol::storeU32(bytes, 12, capture.capture_compare);
      protocol::storeU32(bytes, 16, capture.shifter_overflows);
      protocol::storeU32(bytes, 20, capture.descriptor_errors);
    }
    return;
  }
#endif
  if (request.kind != protocol_v1::CommandKind::kGetStatus) return;
  readiness.rollback_pending = acquisition_controller_.rollbackPending();
  if (readiness.rollback_pending && request.protocol_version == protocol_v3::kProtocolVersion)
    return;
  publishPacketStatistics();
  if (request.protocol_version != protocol_v3::kProtocolVersion) return;
  const auto diagnostic = [&readiness](std::size_t offset, std::uint64_t value) {
    const auto index = (offset - protocol_v3::kStatusResponseAdcCodecCompletedOffset) / 8U;
    readiness.v3_diagnostics[index] = value;
    readiness.v3_diagnostic_validity |= std::uint64_t{1U} << index;
  };
  if (packet_stats_generation_ != 0U &&
      packet_pipeline_.layout().protocol_version == protocol_v3::kProtocolVersion) {
    const auto packet = packet_pipeline_.snapshot();
    for (std::size_t i = 0U; i < 2U; ++i) {
      const auto &codec = deferred_codec::counters[i];
      const std::uint64_t counters[] = {codec.completed, codec.raw, codec.deadline_drops,
          codec.resource_drops, codec.work_ticks, codec.max_work_ticks, codec.max_age_ticks};
      for (std::size_t j = 0U; j < 7U; ++j) readiness.v3_diagnostics[i * 7U + j] = counters[j];
      const auto &layout = packet_pipeline_.layout().streams[i];
      readiness.v3_diagnostics[14U + i * 4U] = packet.source_bytes[i].framed_bytes_transmitted;
      readiness.v3_diagnostics[15U + i * 4U] = layout.item_count;
      readiness.v3_diagnostics[16U + i * 4U] = packet_pipeline_.layout().wireBytes(
          static_cast<stream_layout::Stream>(i), layout.item_count) + protocol_v3::kMinFrameBytes +
          packet_pipeline_.layout().prefixBytes();
      auto retention = static_cast<std::uint64_t>(board::kPacketBufferCount) * layout.coverage_ticks;
#if THINGDAQ_INDEXED_PAGE
      if (i == 1U && board_profile::indexed(static_cast<std::uint8_t>(packet_pipeline_.layout().rate_profile)))
        retention = retention * 8000000U / board_profile::rateFor(
            static_cast<protocol_v3::RateProfile>(packet_pipeline_.layout().rate_profile)).gpio_hz;
#endif
      readiness.v3_diagnostics[17U + i * 4U] = retention;
    }
    readiness.v3_diagnostic_validity = (std::uint64_t{1U} << 22U) - 1U;
    diagnostic(protocol_v3::kStatusResponseAdcLogicalBytesTransmittedOffset,
               packet.source_bytes[0].payload_bytes_transmitted);
    diagnostic(protocol_v3::kStatusResponseAdcEncodedBytesTransmittedOffset,
               packet.sources[0].encoded_bytes_transmitted);
    diagnostic(protocol_v3::kStatusResponseGpioLogicalBytesTransmittedOffset,
               packet.source_bytes[1].payload_bytes_transmitted);
    diagnostic(protocol_v3::kStatusResponseGpioEncodedBytesTransmittedOffset,
               packet.sources[1].encoded_bytes_transmitted);
  }
  const auto health = control_.statistics().snapshot();
#if defined(USB_THINGDAQ_COMPOSITE)
  usb::vendor::publishRunProgress(control_.runId(), health);
#endif
#define V3_DIAGNOSTIC(Name, value) \
    diagnostic(protocol_v3::kStatusResponse##Name##Offset, value)
  V3_DIAGNOSTIC(ParserErrors, health.parser_errors);
  V3_DIAGNOSTIC(TransportErrors, health.transport_errors);
  V3_DIAGNOSTIC(PacketReadyHighWater, health.packet_queue.ready_high_water);
  V3_DIAGNOSTIC(PacketTransmitHighWater, health.packet_queue.transmit_high_water);
  V3_DIAGNOSTIC(AdcDmaErrorEvents, health.adc_capture.dma_error_events);
  V3_DIAGNOSTIC(AdcEtcErrorEvents, health.adc_capture.adc_etc_error_events);
  // Controller::publishStatistics projects the paired bank into the logical
  // GPIO counters too. The auxiliary copy describes the same fault.
  V3_DIAGNOSTIC(GpioHardwareErrors, health.gpio_raw_capture.hardware_errors);
  V3_DIAGNOSTIC(AdcRawInvariantErrors, health.adc_capture.invariant_errors);
  V3_DIAGNOSTIC(GpioRawInvariantErrors, health.gpio_raw_capture.invariant_errors);
  V3_DIAGNOSTIC(PacketInvalidOperations, health.packet_queue.invalid_operations);
  V3_DIAGNOSTIC(PacketEncodingRejections, health.packet_queue.encoding_rejections);
#undef V3_DIAGNOSTIC
}

THINGDAQ_RUNTIME_COLD_CODE(".flashmem.runtime.service")
LoopReport FirmwareRuntime::service() {
  LoopReport report{};
#if defined(USB_THINGDAQ_COMPOSITE) || !defined(ARDUINO_TEENSY40)
  auto &stream = transport_.stream();
  if (stream.recoveryPending()) {
    usb::SessionRunSummary summary;
    if (endAcquisitionSession(summary, report)) stream.finishRecovery(summary);
    return report;
  }
#endif
  report.receive = transport_.serviceReceive();
  if (transport_.takeSessionStarted()) {
    control_.beginHostSession();
  }
  // Preserve per-epoch queue high-water marks before takeCommand() removes the
  // newly received request.  This lightweight transport-only observation
  // replaces the former complete data-path snapshot at this point.
  observeTransportQueueDepths();
  const std::uint64_t now_ticks = clock_.nowTicks();

  protocol::ParsedCommand command{};
  protocol::ControlFrame response{};
  bool response_ready = false;
  if (transport_.takeCommand(command)) {
    report.command_dispatched = true;
    if (command.rejected()) {
      report.rejected_command_dispatched = true;
      const protocol::Result encoded = protocol::encodeRejectedFrameResponse(
          command.rejected_request_id, command.rejected_kind,
          command.rejected_version, command.rejection_error, response,
          control_.runId());
      if (encoded.ok()) {
        response_ready = true;
      } else {
        report.internal_error = true;
        control_.statistics().recordTransportError();
        report.response_reservation_abandoned =
            transport_.abandonResponseReservation();
      }
    } else {
      control::DispatchReadiness readiness{};
#if THINGDAQ_STATIC_BANK
      const bool reserved_legacy =
          command.request.protocol_version != protocol_v3::kProtocolVersion &&
          control_.bankReserved();
      if (!reserved_legacy)
#endif
      {
        populateQueryReadiness(command.request, readiness);
        if (command.request.kind == protocol_v1::CommandKind::kResetStats) {
          readiness.statistics_reset_ready =
              dataPathQuiescent() && transport_.responseQueueDepth() == 0U;
        }
      }
      if (command.request.kind == protocol::kGetRuntimeHealth && health_reader_ != nullptr) {
        readiness.runtime_health = health_reader_();
      }
      if (command.request.kind == protocol::kGetTemperature && temperature_reader_ != nullptr) {
        readiness.temperature = temperature_reader_();
      }
      benchmark::RunResult benchmark_result{};
      gpio_clock::RunResult gpio_clock_result{};
      gpio_diagnostic::RunResult gpio_capture_result{};
      protocol::GpioCaptureDiagnosticResponse gpio_capture_response{};
#if THINGDAQ_STATIC_BANK
      if (command.request.protocol_version == protocol_v3::kProtocolVersion &&
          static_cast<protocol_v3::CommandKind>(command.request.kind) == protocol_v3::CommandKind::kStaticBank) {
        readiness.configuration_ready = dataPathQuiescent();
      } else if (reserved_legacy) {
        // Legacy diagnostics can claim both banks before dispatch. Skip all their preparation.
      } else
#endif
      if (command.request.kind == protocol_v1::CommandKind::kConfigure) {
        readiness.configuration_ready = dataPathQuiescent();
        if (readiness.configuration_ready &&
            command.request.protocol_version != protocol_v3::kProtocolVersion &&
            acquisition::Controller::isExecutableConfiguration(
                command.request.configuration)) {
          readiness.configuration_ready =
              acquisition_controller_.readyForStart(
                  command.request.configuration,
                  control::ControlState::nextRunId(control_.runId()));
        }
      } else if (command.request.kind == protocol_v1::CommandKind::kStart) {
        readiness.defer_v3_start = true;
        readiness.start_ready = dataPathQuiescent();
        if (readiness.start_ready &&
            acquisition::Controller::isExecutableConfiguration(
                control_.startConfiguration(command.request.protocol_version))) {
          readiness.start_ready = acquisition_controller_.readyForStart(
              control_.startConfiguration(command.request.protocol_version),
              control::ControlState::nextRunId(control_.runId()));
        }
      } else if (command.request.kind ==
                     protocol_v1::CommandKind::kChecksumBenchmark &&
                 control_.state() == protocol_v1::DeviceState::kIdle &&
                 checksum_benchmark_ != nullptr && dataPathQuiescent()) {
        benchmark_result =
            checksum_benchmark_->run(command.request.checksum_benchmark);
        if (benchmark_result.ok()) {
          readiness.checksum_benchmark_response = &benchmark_result.response;
          readiness.checksum_benchmark_error = protocol_v1::ErrorCode::kOk;
        } else if (benchmark_result.status ==
                   benchmark::RunStatus::kInvalidRequest) {
          readiness.checksum_benchmark_error =
              protocol_v1::ErrorCode::kInvalidPayload;
        } else {
          readiness.checksum_benchmark_error =
              protocol_v1::ErrorCode::kInternalError;
        }
      } else if (command.request.kind ==
                     protocol_v1::CommandKind::kChecksumBenchmark &&
                 control_.state() == protocol_v1::DeviceState::kIdle &&
                 checksum_benchmark_ != nullptr && !dataPathQuiescent()) {
        readiness.checksum_benchmark_error =
            protocol_v1::ErrorCode::kBusy;
      } else if (command.request.kind ==
                     protocol_v1::CommandKind::kGpioClockDiagnostic &&
                 control_.state() == protocol_v1::DeviceState::kIdle &&
                 gpio_clock_diagnostic_ != nullptr && dataPathQuiescent()) {
        gpio_clock_result = gpio_clock_diagnostic_->run(
            command.request.gpio_clock_diagnostic);
        if (gpio_clock_result.ok()) {
          readiness.gpio_clock_response = &gpio_clock_result.response;
          readiness.gpio_clock_error = protocol_v1::ErrorCode::kOk;
        } else if (gpio_clock_result.status ==
                   gpio_clock::RunStatus::kInvalidRequest) {
          readiness.gpio_clock_error = protocol_v1::ErrorCode::kInvalidPayload;
        } else {
          readiness.gpio_clock_error = protocol_v1::ErrorCode::kInternalError;
        }
      } else if (command.request.kind ==
                     protocol_v1::CommandKind::kGpioClockDiagnostic &&
                 control_.state() == protocol_v1::DeviceState::kIdle &&
                 !dataPathQuiescent()) {
        readiness.gpio_clock_error = protocol_v1::ErrorCode::kBusy;
      } else if (command.request.kind ==
                     protocol_v1::CommandKind::kGpioCaptureDiagnostic &&
                 control_.state() == protocol_v1::DeviceState::kIdle &&
                 !input_experiment::kReleaseFixed1MHz &&
                 gpio_capture_diagnostic_ != nullptr && dataPathQuiescent()) {
        gpio_capture_result =
            command.request.protocol_version == protocol_v2::kProtocolVersion
                ? gpio_capture_diagnostic_->runAuxiliary()
                : gpio_capture_diagnostic_->run();
        if (gpio_capture_result.ok()) {
          gpio_capture_response = gpioDiagnosticResponse(
              *gpio_capture_diagnostic_, gpio_capture_result.snapshot);
          readiness.gpio_capture_response = &gpio_capture_response;
          readiness.gpio_capture_error = protocol_v1::ErrorCode::kOk;
        } else {
          readiness.gpio_capture_error =
              protocol_v1::ErrorCode::kInternalError;
        }
      } else if (command.request.kind ==
                     protocol_v1::CommandKind::kGpioCaptureDiagnostic &&
                 control_.state() == protocol_v1::DeviceState::kIdle &&
                 !dataPathQuiescent()) {
        readiness.gpio_capture_error = protocol_v1::ErrorCode::kBusy;
      }
      const control::DispatchResult dispatched =
          control_.dispatch(command.request, response, readiness);
      // A rejected START already returned control to IDLE, so an explicit
      // STOP emits no event. Only acknowledge it after verified teardown.
      if (dispatched.commandAccepted() &&
          command.request.kind == protocol_v1::CommandKind::kStop &&
          acquisition_controller_.rollbackPending() &&
          !acquisition_controller_.stop(report)) {
        report.internal_error = true;
      }
      if (dispatched.commandAccepted() &&
          command.request.kind ==
              protocol_v1::CommandKind::kResetStats) {
        resetTransportStatisticsEpoch();
        packet_stats_generation_ = 0U;
      }
      if (dispatched.responseReady()) {
        response_ready = true;
      } else {
        recoverResponsePath(command.request, response, false, report);
      }
    }
  }

  // Arm or stop the data path before admitting the corresponding successful
  // response. A START can therefore never be acknowledged until all resources
  // have accepted the new epoch.
  applyPendingEvents(control_.takePendingEvents(), now_ticks, report);
  if (report.internal_error && response_ready) {
    // Hardware rejection is not a USB transport failure.
    const bool rejected_arm = command.request.protocol_version == protocol_v3::kProtocolVersion &&
        (report.events.has(control::Event::kStartEpoch) || acquisition_controller_.rollbackPending());
    if (rejected_arm && report.events.has(control::Event::kStartEpoch))
      control_.statistics().recordCommandRejected(protocol_v1::ErrorCode::kInternalError);
    recoverResponsePath(command.request, response, rejected_arm, report);
    response_ready = false;
  }
  if (response_ready && command.request.protocol_version == protocol_v3::kProtocolVersion &&
      command.request.kind == protocol_v1::CommandKind::kStop &&
      (response.view().data[protocol_v3::kHeaderFlagsOffset + 1U] & 0x80U) == 0U) {
    // STOP may expose complete raw DMA blocks. Finish the existing bounded
    // drain visit before reporting pending packet frames to the host.
    packet_pipeline_.setDeferredClock(now_ticks);
    acquisition_controller_.service(report);
    protocol::V3Status stopped{};
    stopped.pending_frames = static_cast<std::uint32_t>(packet_pipeline_.snapshot().pending_frames);
    stopped.state = stopped.pending_frames != 0U ? protocol_v3::DeviceState::kDraining
                                                : protocol_v3::DeviceState::kStopped;
    if (report.internal_error ||
        !protocol::encodeV3StatusResponse(command.request, control_.runId(), stopped, response).ok()) {
      recoverResponsePath(command.request, response, false, report);
      response_ready = false;
    }
  }
  if (response_ready) {
    report.response_queued = transport_.queueResponse(response);
    if (!report.response_queued) {
      recoverResponsePath(command.request, response, true, report);
    } else {
      observeTransportQueueDepths();
    }
  }
  // Response-path recovery can create one STOP event after the first event
  // pass. Consume it now so a failed START cannot generate data for one loop.
  applyPendingEvents(control_.takePendingEvents(), now_ticks, report);

  // Pattern construction, framing/checksum work, queue ownership, and USB all
  // stay in this bounded cooperative path. Newly due work is promoted and
  // offered to CDC during the same visit. The production clock is polled; no
  // pacing ISR is installed.
  packet_pipeline_.setDeferredClock(clock_.nowTicks());
  report.synthetic = synthetic_source_.service(now_ticks, packet_pipeline_);
  // Spend at most one rollback attempt per loop, including START's initial
  // cleanup or an explicit STOP above. Active runs keep both service visits.
  if (!report.physical_drain_pending || !acquisition_controller_.rollbackPending()) {
    acquisition_controller_.service(report);
  }
  if (report.physical_fault_detected &&
      control_.state() != protocol_v1::DeviceState::kIdle) {
    recoverPhysicalFault(now_ticks, report);
  }
  // Promote and transmit only after servicing physical ownership. While the
  // high-speed core drains that bounded 8 KiB visit, service ownership again
  // so ADC/GPIO completions cannot be hidden behind USB catch-up work.
  report.packet_promotion_before_second_acquisition =
      packet_pipeline_.serviceReadyFrames();
  report.transmit_before_second_acquisition = transport_.serviceTransmit();

  if (!acquisition_controller_.rollbackPending()) {
    acquisition_controller_.service(report);
  }
  if (report.physical_fault_detected &&
      control_.state() != protocol_v1::DeviceState::kIdle) {
    recoverPhysicalFault(now_ticks, report);
  }
  report.packet_promotion = packet_pipeline_.serviceReadyFrames();
  report.transmit = transport_.serviceTransmit();
  // One codec block only after bounded high-priority work has caught up.
  // Keep interrupts enabled. Expire deadlines even when no CPU slack exists.
  const bool slack = !report.adc_packer.work_limit_reached &&
      !report.aux_gpio_packer.work_limit_reached && !report.gpio_packer.raw_work_limit_reached &&
      !report.command_dispatched && !report.physical_fault_detected;
  packet_pipeline_.serviceDeferred(clock_.nowTicks(), slack ? 1U : 0U,
      [](void *context) { return static_cast<FirmwareRuntime *>(context)->clock_.nowTicks(); }, this);
  return report;
}

#if defined(USB_THINGDAQ_COMPOSITE) || !defined(ARDUINO_TEENSY40)
THINGDAQ_RUNTIME_COLD_CODE(".flashmem.runtime.serial_query")
void FirmwareRuntime::answerSerialQuery(const protocol::ParsedCommand& command,
                                       control::RequestHistory& history,
                                       protocol::ControlFrame& response) {
  if (command.rejected()) {
    protocol::encodeRejectedFrameResponse(command.rejected_request_id, command.rejected_kind,
        command.rejected_version, command.rejection_error, response, control_.runId());
    return;
  }
  const auto& request = command.request;
  using protocol_v1::ErrorCode;
  if (!history.remember(request.request_id)) {
    protocol::encodeTypedErrorResponse(request, control_.runId(), ErrorCode::kInvalidRequestId, response);
    return;
  }
  control::DispatchReadiness readiness{};
  if (protocol::isV3CarrierQuery(request) ||
      ((request.kind == protocol_v1::CommandKind::kGetStatus ||
        static_cast<protocol_v3::CommandKind>(request.kind) == protocol_v3::CommandKind::kGetGpioCapture) &&
       request.protocol_version == protocol_v3::kProtocolVersion))
    populateQueryReadiness(request, readiness);
  ErrorCode command_error;
  if (!control_.encodeQuery(request, readiness, response, command_error).ok())
    protocol::encodeTypedErrorResponse(request, control_.runId(), ErrorCode::kInternalError, response);
}

THINGDAQ_RUNTIME_COLD_CODE(".flashmem.runtime.serial_visit")
void SerialQueryPort::service(FirmwareRuntime& runtime, usb::ByteStream& stream,
                              std::uint32_t generation) {
  if (!stream.sessionOpen()) {
    open_ = false;
    return;
  }
  if (!open_ || generation != generation_) {
    open_ = true;
    generation_ = generation;
    history_.clear();
    buffers_.parser.reset();
    buffers_.response.clear();
    rx_offset_ = rx_size_ = tx_offset_ = 0;
  }
  auto& response = buffers_.response;
  if (response.size() == 0) {
    auto& rx = buffers_.rx;
    if (rx_offset_ == rx_size_) {
      const auto n = stream.read(rx.data(), rx.size());
      if (n <= 0 || static_cast<std::size_t>(n) > rx.size()) return;
      rx_size_ = static_cast<std::size_t>(n);
      rx_offset_ = 0;
    }
    protocol::ParsedCommand command{};
    const auto fed = buffers_.parser.feed({rx.data() + rx_offset_, rx_size_ - rx_offset_}, command);
    rx_offset_ += fed.consumed;
    if (!fed.command_ready && !fed.rejection_ready) return;
    runtime.answerSerialQuery(command, history_, response);
  }
  const auto capacity = stream.availableForWrite();
  if (response.size() == 0 || capacity <= 0) return;
  const auto count = std::min({response.size() - tx_offset_, kTxBudget,
                               static_cast<std::size_t>(capacity)});
  const auto written = stream.write(response.data() + tx_offset_, count);
  if (written <= 0 || static_cast<std::size_t>(written) > count) return;
  tx_offset_ += static_cast<std::size_t>(written);
  if (tx_offset_ == response.size()) {
    response.clear();
    tx_offset_ = 0;
  }
}

THINGDAQ_RUNTIME_COLD_CODE(".flashmem.runtime.end_session")
bool FirmwareRuntime::endAcquisitionSession(usb::SessionRunSummary &summary, LoopReport &report) {
  // The adapter holds the port closed until both runtime and USB DMA retire.
  // Observe close even if it and the last write happened in the same visit.
  report.receive = transport_.serviceReceive();
  if (!control_.recoverToIdle()) return false;
  applyPendingEvents(control_.takePendingEvents(), clock_.nowTicks(), report);
  acquisition_controller_.service(report);
  packet_pipeline_.discardSessionFrames();
  if (!dataPathQuiescent() || packet_pipeline_.acceptingFrames()) return false;

  control_.endHostSession();
  publishPacketStatistics();
  const auto final = control_.statistics().snapshot();
#if defined(USB_THINGDAQ_COMPOSITE)
  usb::vendor::publishRunProgress(control_.runId(), final);
#endif
  summary = {control_.runId(), 0, final.data_path.adc.items_transmitted,
             final.data_path.gpio.items_transmitted, final.adc_items_dropped,
             final.gpio_items_dropped, final.adc_capture.stop_discarded_pairs,
             final.gpio_raw_capture.stop_discarded_samples};
  return true;
}

#endif

THINGDAQ_RUNTIME_COLD_CODE(".flashmem.runtime.physical_fault")
void FirmwareRuntime::recoverPhysicalFault(std::uint64_t now_ticks,
                                           LoopReport &report) {
  report.recovered_to_idle = control_.recoverToIdle();
  if (!report.recovered_to_idle) {
    report.internal_error = true;
  }
  // The controller has already initiated fail-safe source teardown. Consume
  // ControlState's STOP signal in the same visit so a failed trigger cleanup
  // is retried without leaving the externally visible state RUNNING.
  applyPendingEvents(control_.takePendingEvents(), now_ticks, report);
}

THINGDAQ_RUNTIME_COLD_CODE(".flashmem.runtime.pending_events")
void FirmwareRuntime::applyPendingEvents(
    const control::PendingEvents &events, std::uint64_t now_ticks,
    LoopReport &report) {
  if (events.mask == 0U) {
    return;
  }
  report.events.mask = static_cast<std::uint8_t>(report.events.mask | events.mask);
  report.events.run_id = events.run_id;
  report.events.stats_generation = events.stats_generation;

  if (events.has(control::Event::kStop)) {
    if (acquisition_controller_.active()) {
      if (!acquisition_controller_.stop(report)) {
        return;
      }
    } else if (!acquisition_controller_.drainPending()) {
      synthetic_source_.stop();
      report.synthetic_production_stopped = true;
      report.packet_stop = packet_pipeline_.stopProduction();
      report.packet_production_stopped = true;
    }
  }
  if (events.has(control::Event::kStartEpoch)) {
    const auto config = control_.appliedConfiguration();
    const auto layout = acquisition::Controller::runLayout(config);
    if (!layout.ok()) {
      report.internal_error = true;
      return;
    }
    const bool v3 = config.protocol_version == protocol_v3::kProtocolVersion;
    // Publish the last drained bytes even if the host skipped a final STATUS.
    if (v3) publishPacketStatistics();
    const auto previous_layout = packet_pipeline_.layout();
    report.packet_start_status = packet_pipeline_.reserveRun(
        events.run_id, config.data_checksum_algorithm, config.stream_mask, layout.layout);
    report.packet_run_started = report.packet_start_status == packet::OperationStatus::kOk;
    if (!report.packet_run_started) {
      report.internal_error = true;
      return;
    }
    if (!v3) {
      packet_pipeline_.commitRun();
      resetTransportStatisticsEpoch();
    }
    if (acquisition::Controller::isExecutableConfiguration(config)) {
      if (!acquisition_controller_.start(config, events.run_id, now_ticks, report)) {
        report.internal_error = true;
      }
    } else {
      report.synthetic_start_status = synthetic_source_.startRun(
          events.run_id, config, now_ticks, packet_pipeline_);
      report.synthetic_run_started =
          report.synthetic_start_status == synthetic::OperationStatus::kOk;
      if (!report.synthetic_run_started) {
        report.packet_stop = packet_pipeline_.stopProduction();
        report.packet_production_stopped = true;
        report.internal_error = true;
      }
    }
    if (report.internal_error) {
      if (v3) packet_pipeline_.cancelReservation(previous_layout);
      return;
    }
    if (v3) {
      packet_pipeline_.commitRun();
      control_.commitV3Start();
      resetTransportStatisticsEpoch();
    }
    packet_stats_generation_ = events.stats_generation;
  }
}

THINGDAQ_RUNTIME_COLD_CODE(".flashmem.runtime.publish_statistics")
void FirmwareRuntime::publishPacketStatistics() {
  const bool data_generation_active =
      packet_stats_generation_ != 0U &&
      packet_stats_generation_ == control_.statistics().generation() &&
      packet_pipeline_.runId() == control_.runId();
  if (data_generation_active) {
    const packet::PipelineSnapshot pipeline = packet_pipeline_.snapshot();
    stats::DataPathProgress progress{};
    const auto copy = [](const packet::SourceCounters &source,
                         const packet::SourceByteCounters &bytes,
                         stats::StreamProgress &destination) {
      destination.frames_generated = source.frames_produced;
      destination.items_generated = source.items_produced;
      destination.frames_framed = source.frames_framed;
      destination.items_framed = source.items_framed;
      destination.frames_emitted = source.frames_emitted;
      destination.items_emitted = source.items_emitted;
      destination.frames_transmitted = source.frames_transmitted;
      destination.items_transmitted = source.items_transmitted;
      destination.frames_dropped = source.frames_dropped;
      destination.items_dropped = source.items_dropped;
      destination.frames_evicted = source.frames_evicted;
      destination.frames_evicted_after_promotion =
          source.frames_evicted_after_promotion;
      destination.frames_dropped_after_framing =
          source.frames_dropped_after_framing;
      destination.frames_dropped_after_promotion =
          source.frames_dropped_after_promotion;
      destination.payload_bytes_produced = bytes.payload_bytes_produced;
      destination.payload_bytes_framed = bytes.payload_bytes_framed;
      destination.payload_bytes_emitted = bytes.payload_bytes_emitted;
      destination.payload_bytes_transmitted =
          bytes.payload_bytes_transmitted;
      destination.payload_bytes_dropped = bytes.payload_bytes_dropped;
      destination.framed_bytes_framed = bytes.framed_bytes_framed;
      destination.framed_bytes_emitted = bytes.framed_bytes_emitted;
      destination.framed_bytes_transmitted =
          bytes.framed_bytes_transmitted;
    };
    copy(pipeline.sources[packet::streamIndex(packet::Stream::kAdc)],
         pipeline.source_bytes[packet::streamIndex(packet::Stream::kAdc)],
         progress.adc);
    copy(pipeline.sources[packet::streamIndex(packet::Stream::kGpio)],
         pipeline.source_bytes[packet::streamIndex(packet::Stream::kGpio)],
         progress.gpio);
    control_.statistics().publishDataPath(progress);
    stats::PacketQueueProgress queues{};
    queues.filling_depth_by_source = pipeline.filling_depth_by_source;
    queues.ready_depth = pipeline.ready_queue_depth;
    queues.transmit_depth = pipeline.transmit_queue_depth;
    queues.owned_depth = pipeline.buffers_owned;
    queues.ready_depth_by_source = pipeline.ready_depth_by_source;
    queues.transmit_depth_by_source = pipeline.transmit_depth_by_source;
    for (std::size_t index = 0U; index < packet::kStreamCount; ++index) {
      queues.ready_high_water_by_source[index] =
          pipeline.sources[index].ready_queue_high_water;
      queues.transmit_high_water_by_source[index] =
          pipeline.sources[index].transmit_queue_high_water;
    }
    queues.ready_high_water = pipeline.ready_queue_high_water;
    queues.transmit_high_water = pipeline.transmit_queue_high_water;
    queues.owned_high_water = pipeline.buffers_owned_high_water;
    queues.frames_promoted = pipeline.frames_promoted;
    queues.fairness_deferrals = pipeline.fairness_deferrals;
    queues.pressure_evictions = pipeline.pressure_evictions;
    queues.capacity_drops_without_evictable_frame =
        pipeline.capacity_drops_without_evictable_frame;
    queues.accounted_frame_skew = pipeline.accounted_frame_skew;
    queues.data_payload_bytes_transmitted =
        pipeline.data_payload_bytes_transmitted;
    queues.data_framed_bytes_transmitted =
        pipeline.data_framed_bytes_transmitted;
    queues.pool_exhaustions = pipeline.pool_exhaustions;
    queues.invalid_operations = pipeline.invalid_operations;
    queues.encoding_rejections = pipeline.encoding_rejections;
    queues.ready_queue_rejections = pipeline.ready_queue_rejections;
    queues.transmit_queue_rejections = pipeline.transmit_queue_rejections;
    control_.statistics().publishPacketQueues(queues);
    acquisition_controller_.publishStatistics(control_.runId());
  }
  const usb::TransportSnapshot transport = transport_.snapshot();
  if (transport.command_queue_depth > transport_command_queue_high_water_) {
    transport_command_queue_high_water_ = transport.command_queue_depth;
  }
  if (transport.response_queue_depth > transport_response_queue_high_water_) {
    transport_response_queue_high_water_ = transport.response_queue_depth;
  }
  stats::UsbProgress usb{};
  usb.short_capacity_deferrals = counterDelta(
      transport.short_capacity_deferrals,
      transport_stats_baseline_.short_capacity_deferrals);
  usb.rx_stall_events = counterDelta(
      transport.rx_stall_events, transport_stats_baseline_.rx_stall_events);
  usb.tx_stall_events = counterDelta(
      transport.tx_stall_events, transport_stats_baseline_.tx_stall_events);
  usb.io_errors = counterDelta(transport.io_errors,
                               transport_stats_baseline_.io_errors);
  usb.responses_queued = counterDelta(
      transport.responses_queued,
      transport_stats_baseline_.responses_queued);
  usb.responses_completed = counterDelta(
      transport.responses_completed,
      transport_stats_baseline_.responses_completed);
  usb.response_queue_rejections = counterDelta(
      transport.response_queue_rejections,
      transport_stats_baseline_.response_queue_rejections);
  usb.response_reservations_abandoned = counterDelta(
      transport.response_reservations_abandoned,
      transport_stats_baseline_.response_reservations_abandoned);
  usb.command_queue_depth = transport.command_queue_depth;
  usb.response_queue_depth = transport.response_queue_depth;
  usb.lower_priority_queue_depth = transport.lower_priority_queue_depth;
  usb.command_queue_high_water = transport_command_queue_high_water_;
  usb.response_queue_high_water = transport_response_queue_high_water_;
  usb.active_frame_bytes_sent = transport.active_frame_bytes_sent;
  usb.active_frame_size = transport.active_frame_size;
  control_.statistics().publishUsb(usb);
}

THINGDAQ_RUNTIME_COLD_CODE(".flashmem.runtime.reset_transport_statistics")
void FirmwareRuntime::resetTransportStatisticsEpoch() {
  transport_stats_baseline_ = transport_.snapshot();
  transport_command_queue_high_water_ =
      transport_stats_baseline_.command_queue_depth;
  transport_response_queue_high_water_ =
      transport_stats_baseline_.response_queue_depth;
}

THINGDAQ_RUNTIME_COLD_CODE(".flashmem.runtime.observe_transport_queues")
void FirmwareRuntime::observeTransportQueueDepths() {
  const usb::TransportSnapshot transport = transport_.snapshot();
  if (transport.command_queue_depth > transport_command_queue_high_water_) {
    transport_command_queue_high_water_ = transport.command_queue_depth;
  }
  if (transport.response_queue_depth > transport_response_queue_high_water_) {
    transport_response_queue_high_water_ = transport.response_queue_depth;
  }
}

THINGDAQ_RUNTIME_COLD_CODE(".flashmem.runtime.quiescence")
bool FirmwareRuntime::dataPathQuiescent() const {
  return packet_pipeline_.quiescent() && !synthetic_source_.running() &&
         acquisition_controller_.quiescent();
}

THINGDAQ_RUNTIME_COLD_CODE(".flashmem.runtime.gpio_diagnostic_response")
protocol::GpioCaptureDiagnosticResponse
FirmwareRuntime::gpioDiagnosticResponse(
    const gpio_diagnostic::Runner &runner,
    const gpio_diagnostic::Snapshot &snapshot) {
  const gpio_diagnostic::FixtureDeclaration declaration =
      runner.declaration();
  const gpio_diagnostic::Plan plan = runner.plan();
  protocol::GpioCaptureDiagnosticResponse response{};
  response.mode = static_cast<protocol_v1::GpioCaptureDiagnosticMode>(
      snapshot.mode);
  response.metadata_kind =
      static_cast<std::uint8_t>(declaration.metadata_kind);
  response.drive_safety = static_cast<std::uint8_t>(declaration.drive_safety);
  response.stimulus_kind =
      static_cast<std::uint8_t>(declaration.stimulus_kind);
  response.fixture_identity = snapshot.fixture_identity;
  response.stimulus_identity = snapshot.stimulus_identity;
  response.hardware_error_flags = snapshot.hardware_error_flags;
  const auto addFlag = [&response](protocol_v1::GpioCaptureDiagnosticFlag flag,
                                   bool enabled) {
    if (enabled) {
      response.diagnostic_flags |= static_cast<std::uint32_t>(flag);
    }
  };
  addFlag(protocol_v1::GpioCaptureDiagnosticFlag::kAvailable, true);
  addFlag(protocol_v1::GpioCaptureDiagnosticFlag::kDeclarationValid,
          plan.declaration_valid);
  addFlag(protocol_v1::GpioCaptureDiagnosticFlag::kOutputDrivePermitted,
          plan.output_drive_permitted);
  addFlag(protocol_v1::GpioCaptureDiagnosticFlag::kExternalStimulusDeclared,
          plan.external_stimulus_declared);
  addFlag(protocol_v1::GpioCaptureDiagnosticFlag::kDmaCaptureExercised,
          snapshot.dma_capture_exercised);
  addFlag(
      protocol_v1::GpioCaptureDiagnosticFlag::kPackedObservationExercised,
      snapshot.packed_observation_exercised);
  addFlag(protocol_v1::GpioCaptureDiagnosticFlag::kOutputDriveExercised,
          snapshot.output_drive_exercised);
  addFlag(protocol_v1::GpioCaptureDiagnosticFlag::
              kExternalTransitionValidationExercised,
          snapshot.external_transition_validation_exercised);
  addFlag(protocol_v1::GpioCaptureDiagnosticFlag::kFinalInputSafe,
          snapshot.final_input_safe);
  response.dwt_counter_hz = snapshot.dwt_counter_hz;
  response.dwt_elapsed_cycles = snapshot.dwt_elapsed_cycles;
  response.dma_samples_captured = snapshot.dma_samples_captured;
  response.complete_samples_retained = snapshot.complete_samples_retained;
  response.samples_analyzed = snapshot.samples_analyzed;
  response.stopped_partial_samples = snapshot.stopped_partial_samples;
  response.raw_word_and = snapshot.raw_word_and;
  response.raw_word_or = snapshot.raw_word_or;
  response.observed_transitions = snapshot.observed_transitions;
  response.mapping_values_checked = snapshot.mapping_values_checked;
  response.mapping_failures = snapshot.mapping_failures;
  response.unstable_samples = snapshot.unstable_samples;
  response.packed_value_and = snapshot.packed_value_and;
  response.packed_value_or = snapshot.packed_value_or;
  response.first_packed_value = snapshot.first_packed_value;
  response.last_packed_value = snapshot.last_packed_value;
  response.gpr27_before = snapshot.registers.gpr27_before;
  response.gpr27_configured = snapshot.registers.gpr27_configured;
  response.gpr27_after = snapshot.registers.gpr27_after;
  response.gpio2_gdir_before = snapshot.registers.gpio2_gdir_before;
  response.gpio2_gdir_configured = snapshot.registers.gpio2_gdir_configured;
  response.gpio2_gdir_after = snapshot.registers.gpio2_gdir_after;
  response.gpio2_psr_before = snapshot.registers.gpio2_psr_before;
  response.gpio2_psr_configured = snapshot.registers.gpio2_psr_configured;
  response.gpio2_psr_after = snapshot.registers.gpio2_psr_after;
  response.pit_ldval_configured = snapshot.registers.pit_ldval_configured;
  response.pit_tctrl_configured = snapshot.registers.pit_tctrl_configured;
  response.dmamux_chcfg_configured =
      snapshot.registers.dmamux_chcfg_configured;
  response.dma_erq_configured = snapshot.registers.dma_erq_configured;
  response.dma_err_final = snapshot.registers.dma_err_final;
  response.tcd_citer_configured = snapshot.registers.tcd_citer_configured;
  response.tcd_biter_configured = snapshot.registers.tcd_biter_configured;
  response.tcd_csr_configured = snapshot.registers.tcd_csr_configured;
  response.edma_priority_configured =
      snapshot.registers.edma_priority_configured;
  response.analysis_sample_limit = plan.analysis_sample_limit;
  if (snapshot.auxiliary_capture) {
    response.bank_count = 2U;
    response.aux_bank_mode = protocol_v2::AuxBankMode::kInput;
    response.selected_rate_profile = protocol_v2::kDefaultRateProfile;
    response.aux_electrically_unstimulated =
        snapshot.aux_electrically_unstimulated;
    response.aux_external_transition_checks_run =
        snapshot.aux_external_transition_checks_run;
    response.configured_rate_hz = snapshot.configured_rate_hz;
    response.aux_hardware_error_flags = snapshot.aux_hardware_error_flags;
    response.aux_diagnostic_flags = response.diagnostic_flags;
    response.aux_dma_samples_captured = snapshot.aux_dma_samples_captured;
    response.aux_complete_samples_retained =
        snapshot.aux_complete_samples_retained;
    response.aux_samples_analyzed = snapshot.aux_samples_analyzed;
    response.aux_stopped_partial_samples =
        snapshot.aux_stopped_partial_samples;
    response.aux_raw_word_and = snapshot.aux_raw_word_and;
    response.aux_raw_word_or = snapshot.aux_raw_word_or;
    response.aux_observed_transitions = snapshot.aux_observed_transitions;
    response.aux_packed_value_and = snapshot.aux_packed_value_and;
    response.aux_packed_value_or = snapshot.aux_packed_value_or;
    response.aux_first_packed_value = snapshot.aux_first_packed_value;
    response.aux_last_packed_value = snapshot.aux_last_packed_value;
    response.gpr26_before = snapshot.registers.gpr26_before;
    response.gpr26_configured = snapshot.registers.gpr26_configured;
    response.gpr26_after = snapshot.registers.gpr26_after;
    response.gpio1_gdir_before = snapshot.registers.gpio1_gdir_before;
    response.gpio1_gdir_configured = snapshot.registers.gpio1_gdir_configured;
    response.gpio1_gdir_after = snapshot.registers.gpio1_gdir_after;
    response.gpio1_psr_before = snapshot.registers.gpio1_psr_before;
    response.gpio1_psr_configured = snapshot.registers.gpio1_psr_configured;
    response.gpio1_psr_after = snapshot.registers.gpio1_psr_after;
    response.aux_dmamux_chcfg_configured =
        snapshot.registers.aux_dmamux_chcfg_configured;
    response.aux_dma_erq_configured =
        snapshot.registers.aux_dma_erq_configured;
    response.aux_dma_err_final = snapshot.registers.aux_dma_err_final;
    response.aux_tcd_citer_configured =
        snapshot.registers.aux_tcd_citer_configured;
    response.aux_tcd_biter_configured =
        snapshot.registers.aux_tcd_biter_configured;
    response.aux_tcd_csr_configured =
        snapshot.registers.aux_tcd_csr_configured;
    response.aux_edma_priority_configured =
        snapshot.registers.aux_edma_priority_configured;
    response.cache_dma_discards = snapshot.cache_dma_discards;
    response.cache_cpu_invalidations = snapshot.cache_cpu_invalidations;
  }
  return response;
}

THINGDAQ_RUNTIME_COLD_CODE(".flashmem.runtime.response_recovery")
void FirmwareRuntime::recoverResponsePath(
    const protocol::Request &request, protocol::ControlFrame &response,
    bool skip_transport_error, LoopReport &report) {
  report.internal_error = true;
  if (!skip_transport_error) {
    control_.statistics().recordTransportError();
  }
  report.recovered_to_idle = control_.recoverToIdle();

  response.clear();
  const protocol::Result fallback = protocol::encodeTypedErrorResponse(
      request, control_.runId(), protocol_v1::ErrorCode::kInternalError,
      response);
  if (fallback.ok() && transport_.queueResponse(response)) {
    report.response_queued = true;
    return;
  }

  report.response_reservation_abandoned =
      transport_.abandonResponseReservation();
}

#undef THINGDAQ_RUNTIME_COLD_CODE

}  // namespace thingdaq::runtime
