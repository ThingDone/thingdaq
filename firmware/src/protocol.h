#pragma once

#include <array>
#include <cstddef>
#include <cstdint>

#include "carrier.h"
#include "generated/protocol_constants.h"
#include "generated/protocol_v2_constants.h"
#include "input_experiment_profile.h"
#include "runtime_health.h"
#include "temperature.h"
#include "v3_settings.h"

namespace thingdaq::protocol {

// The runtime retains the common v1 enum type; these append-only wire IDs
// are legal exclusively in a v2 envelope. Frozen v1 enums remain unchanged.
inline constexpr auto kGetRuntimeHealth = static_cast<protocol_v1::CommandKind>(
    protocol_v2::CommandKind::kGetRuntimeHealth);
inline constexpr auto kRuntimeHealthRequest = static_cast<protocol_v1::FrameKind>(
    protocol_v2::FrameKind::kGetRuntimeHealthRequest);
inline constexpr auto kRuntimeHealthResponse = static_cast<protocol_v1::FrameKind>(
    protocol_v2::FrameKind::kGetRuntimeHealthResponse);
inline constexpr auto kGetTemperature = static_cast<protocol_v1::CommandKind>(
    protocol_v2::CommandKind::kGetTemperature);
inline constexpr auto kTemperatureRequest = static_cast<protocol_v1::FrameKind>(
    protocol_v2::FrameKind::kGetTemperatureRequest);
inline constexpr auto kTemperatureResponse = static_cast<protocol_v1::FrameKind>(
    protocol_v2::FrameKind::kGetTemperatureResponse);

struct ByteView {
  const std::uint8_t *data = nullptr;
  std::size_t size = 0U;

  constexpr bool valid() const { return data != nullptr || size == 0U; }
};

struct MutableByteView {
  std::uint8_t *data = nullptr;
  std::size_t size = 0U;

  constexpr bool valid() const { return data != nullptr || size == 0U; }
};

enum class ValidationIssue : std::uint8_t {
  kNone,
  kBadMagic,
  kBadVersion,
  kBadKind,
  kBadFlags,
  kBadLength,
  kBadChecksum,
  kBadPayload,
  kBadRequestId,
  kUnsupportedChecksum,
};

struct Result {
  protocol_v1::ErrorCode error = protocol_v1::ErrorCode::kOk;
  ValidationIssue issue = ValidationIssue::kNone;

  constexpr bool ok() const {
    return error == protocol_v1::ErrorCode::kOk;
  }

  static constexpr Result success() { return {}; }
  static constexpr Result failure(protocol_v1::ErrorCode error_code,
                                  ValidationIssue validation_issue) {
    return {error_code, validation_issue};
  }
};

bool loadU16(ByteView input, std::size_t offset, std::uint16_t &value);
bool loadU32(ByteView input, std::size_t offset, std::uint32_t &value);
bool loadU64(ByteView input, std::size_t offset, std::uint64_t &value);
bool storeU16(MutableByteView output, std::size_t offset, std::uint16_t value);
bool storeU32(MutableByteView output, std::size_t offset, std::uint32_t value);
bool storeU64(MutableByteView output, std::size_t offset, std::uint64_t value);

std::uint32_t adler32(ByteView input);
constexpr bool isSupportedChecksum(
    protocol_v1::ChecksumAlgorithm algorithm) {
  const std::uint8_t identifier = static_cast<std::uint8_t>(algorithm);
  return identifier < 32U &&
         (protocol_v1::kSupportedChecksumMask & (1UL << identifier)) != 0U;
}
Result computeChecksum(protocol_v1::ChecksumAlgorithm algorithm, ByteView input,
                       std::uint32_t &result_checksum);

struct FrameHeader {
  protocol_v1::FrameKind kind = protocol_v1::FrameKind::kInfoRequest;
  std::uint16_t flags = 0U;
  protocol_v1::ChecksumAlgorithm checksum_algorithm =
      protocol_v1::kBootstrapChecksumAlgorithm;
  std::uint32_t total_length = 0U;
  std::uint32_t payload_length = 0U;
  std::uint32_t run_id = 0U;
  std::uint32_t sequence = 0U;
  std::uint32_t request_id = 0U;
  std::uint64_t first_sample_ticks = 0U;
  std::uint32_t item_count = 0U;
  std::uint8_t version = protocol_v1::kProtocolVersion;
  std::uint16_t header_length =
      static_cast<std::uint16_t>(protocol_v1::kHeaderSize);
};

struct FrameFields {
  protocol_v1::FrameKind kind = protocol_v1::FrameKind::kInfoRequest;
  std::uint16_t flags = 0U;
  protocol_v1::ChecksumAlgorithm checksum_algorithm =
      protocol_v1::kBootstrapChecksumAlgorithm;
  std::uint32_t run_id = 0U;
  std::uint32_t sequence = 0U;
  std::uint32_t request_id = 0U;
  std::uint64_t first_sample_ticks = 0U;
  std::uint32_t item_count = 0U;
  std::uint8_t version = protocol_v1::kProtocolVersion;
};

// Exact wire shape for a data frame. Protocol v1 callers keep using the
// three-argument encoder below; v2 supplies a generated mode/profile shape.
// For v3, payload/frame bytes include the prefix, while item bytes/count
// describe decoded samples already written after that prefix.
struct DataFrameShape {
  std::uint8_t protocol_version = protocol_v1::kProtocolVersion;
  std::uint32_t item_count = 0U;
  std::uint32_t item_bytes = 0U;
  std::uint32_t item_period_ticks = 0U;
  std::size_t payload_bytes = 0U;
  std::size_t frame_bytes = 0U;
  bool packed_gpio4 = false;
};

struct DecodedFrame {
  FrameHeader header{};
  ByteView payload{};
  std::uint32_t checksum = 0U;
};

template <std::size_t Capacity>
class FixedFrame {
 public:
  static constexpr std::size_t capacity() { return Capacity; }

  constexpr const std::uint8_t *data() const { return storage_.data(); }
  constexpr std::uint8_t *mutableData() { return storage_.data(); }
  constexpr std::size_t size() const { return size_; }
  constexpr ByteView view() const { return {storage_.data(), size_}; }

  constexpr void clear() { size_ = 0U; }

  constexpr bool setSize(std::size_t requested_size) {
    if (requested_size > Capacity) {
      size_ = 0U;
      return false;
    }
    size_ = requested_size;
    return true;
  }

 private:
  std::array<std::uint8_t, Capacity> storage_{};
  std::size_t size_ = 0U;
};

using CommandFrame = FixedFrame<protocol_v3::kMaxCommandFrameBytes>;
using ControlFrame = FixedFrame<protocol_v2::kMaxControlFrameBytes>;
using DataFrame = FixedFrame<protocol_v1::kMaxDataFrameBytes>;
static_assert(protocol_v3::kCapabilitiesResponsePayloadSize +
                  protocol_v3::kMinFrameBytes <= ControlFrame::capacity());

Result decodeFrame(ByteView input, DecodedFrame &frame);
// O(1) envelope/prefix guard for immutable, already checksummed packet pages.
// Does not decode samples or recompute the checksum on each USB short write.
bool validV3DataView(ByteView bytes, std::uint32_t selected_period = 0U);
Result encodeFrameTo(FrameFields fields, ByteView payload,
                     MutableByteView output, std::size_t &written);

// Finalize a fixed data frame around payload bytes already written directly
// into [kHeaderSize, kHeaderSize + kDataPayloadBytes). This avoids a second
// 4048-byte staging allocation/copy while still validating the payload and
// constructing the complete header/checksum before queue admission.
Result encodeDataFrameInPlace(FrameFields fields, MutableByteView frame,
                              std::size_t payload_bytes_written);
Result encodeDataFrameInPlace(FrameFields fields, MutableByteView frame,
                              std::size_t payload_bytes_written,
                              const DataFrameShape &shape);

template <std::size_t Capacity>
Result encodeFrame(FrameFields fields, ByteView payload,
                   FixedFrame<Capacity> &output) {
  std::size_t written = 0U;
  const Result result = encodeFrameTo(
      fields, payload, {output.mutableData(), output.capacity()}, written);
  if (!result.ok() || !output.setSize(written)) {
    output.clear();
    return result.ok()
               ? Result::failure(protocol_v1::ErrorCode::kInvalidLength,
                                 ValidationIssue::kBadLength)
               : result;
  }
  return result;
}

struct Configuration {
  std::uint8_t stream_mask = 0U;
  protocol_v1::Source source = protocol_v1::Source::kHardware;
  protocol_v1::ChecksumAlgorithm data_checksum_algorithm =
      protocol_v1::kDefaultChecksumAlgorithm;
  std::uint32_t data_frame_bytes =
      static_cast<std::uint32_t>(protocol_v1::kDataFrameBytes);
  protocol_v2::AuxBankMode aux_bank_mode =
      protocol_v2::kDefaultAuxBankMode;
  protocol_v2::RateProfile rate_profile =
      input_experiment::kReleaseFixed1MHz
          ? protocol_v2::RateProfile::kAdc1mhzGpio1mhz
          : protocol_v2::kDefaultRateProfile;
  std::uint8_t protocol_version = input_experiment::kReleaseFixed1MHz
      ? protocol_v2::kProtocolVersion : protocol_v1::kProtocolVersion;
  // Set by public v2 control admission; direct experiment harnesses opt out.
  bool legacy_v2 = false;
  settings::Record public_settings{};
};

inline Configuration publicConfiguration(const settings::Record &record) {
  Configuration result{};
  result.stream_mask = record[protocol_v3::kSettingsStreamMaskOffset];
  result.source = static_cast<protocol_v1::Source>(record[protocol_v3::kSettingsSourceOffset]);
  result.data_checksum_algorithm = protocol_v1::ChecksumAlgorithm::kAdler32;
  // The selected RAW maximum includes the public prefix (4032 + 60).
  result.data_frame_bytes = settings::kRawFrameBytes;
  result.aux_bank_mode = static_cast<protocol_v2::AuxBankMode>(record[protocol_v3::kSettingsAuxBankModeOffset]);
  result.rate_profile = static_cast<protocol_v2::RateProfile>(record[protocol_v3::kSettingsRateProfileOffset]);
  result.protocol_version = protocol_v3::kProtocolVersion;
  result.public_settings = record;
  return result;
}

struct ChecksumBenchmarkRequest {
  protocol_v1::ChecksumAlgorithm checksum_algorithm =
      protocol_v1::kDefaultChecksumAlgorithm;
  protocol_v1::BenchmarkVector vector =
      protocol_v1::BenchmarkVector::kEmpty;
  protocol_v1::BenchmarkMemoryRegion memory_region =
      protocol_v1::BenchmarkMemoryRegion::kDtcmPacket;
  protocol_v1::BenchmarkCacheState cache_state =
      protocol_v1::BenchmarkCacheState::kHotOrNative;
  std::uint16_t batch_count = 1U;
  std::uint16_t iterations_per_batch = 1U;
};

struct GpioClockDiagnosticRequest {
  std::uint32_t rate_hz = input_experiment::kReleaseFixed1MHz
      ? 1000000U : protocol_v1::kGpioClockProductionRateHz;
  std::uint16_t event_count = protocol_v1::kGpioClockMaxEventCount;
};

constexpr std::uint32_t benchmarkVectorBytes(
    protocol_v1::BenchmarkVector vector) {
  switch (vector) {
    case protocol_v1::BenchmarkVector::kEmpty:
      return 0U;
    case protocol_v1::BenchmarkVector::kCanonical123456789:
      return 9U;
    case protocol_v1::BenchmarkVector::kBuffer64:
      return 64U;
    case protocol_v1::BenchmarkVector::kBuffer512:
      return 512U;
    case protocol_v1::BenchmarkVector::kFrameCoverage:
      return static_cast<std::uint32_t>(protocol_v1::kDataFrameBytes -
                                        protocol_v1::kTrailerSize);
  }
  return 0U;
}

bool validChecksumBenchmarkRequest(const ChecksumBenchmarkRequest &request);
bool validGpioClockDiagnosticRequest(
    const GpioClockDiagnosticRequest &request);

struct Request {
  protocol_v1::CommandKind kind = protocol_v1::CommandKind::kInfo;
  std::uint32_t request_id = 0U;
  Configuration configuration{};
  settings::Record settings = settings::kBuildDefaults;
  std::uint8_t capability_rate = settings::kBoardDefaults[protocol_v3::kSettingsRateProfileOffset];
  ChecksumBenchmarkRequest checksum_benchmark{};
  GpioClockDiagnosticRequest gpio_clock_diagnostic{};
  std::uint64_t nonce = 0U;
  std::uint8_t protocol_version = protocol_v1::kProtocolVersion;
};

// V3 controls retain the legacy envelope and bounded response storage.
bool isV3Command(std::uint8_t kind);
Result validateV3Settings(ByteView bytes);
constexpr bool isV3CarrierQuery(const Request& request) {
  return request.protocol_version == protocol_v3::kProtocolVersion &&
         static_cast<protocol_v3::CommandKind>(request.kind) ==
             protocol_v3::CommandKind::kGetCarrier;
}
#if THINGDAQ_STATIC_BANK
Result encodeBank(const Request&, std::uint32_t, ByteView, ControlFrame&);
#endif
#if THINGDAQ_GPIO4_PACKED
using CaptureReply = std::array<std::uint8_t, protocol_v3::kGpioCaptureResponsePayloadSize>;
Result encodeCapture(const Request&, std::uint32_t, const CaptureReply&, ControlFrame&);
#endif
Result encodeV3CarrierResponse(const Request& request, std::uint32_t run_id,
                               carrier::Snapshot snapshot, ControlFrame& output);
Result encodeV3SettingsResponse(const Request& request, std::uint32_t run_id,
                                const settings::Applied& applied,
                                ControlFrame& output);
Result encodeV3CapabilitiesResponse(const Request& request,
                                    std::uint32_t run_id,
                                    const settings::Application& application,
                                    ControlFrame& output);
Result encodeV3InfoResponse(const Request& request, std::uint32_t run_id,
                            std::uint32_t serial,
                            const settings::Clocks& clocks,
                            ControlFrame& output);
struct V3Status {
  protocol_v3::DeviceState state = protocol_v3::DeviceState::kStopped;
  std::uint32_t pending_frames = 0U;
  // ADC frames produced/dropped, items produced/dropped; then GPIO.
  std::array<std::uint64_t, 8U> counters{};
  std::array<std::uint64_t, protocol_v3::kStatusDiagnosticCount> diagnostics{};
  std::uint64_t diagnostic_validity = 0U;
};
Result encodeV3StatusResponse(const Request& request, std::uint32_t run_id,
                              const V3Status& status, ControlFrame& output);

struct ParsedCommand {
  CommandFrame frame{};
  Request request{};
  protocol_v1::ErrorCode rejection_error = protocol_v1::ErrorCode::kOk;
  std::uint32_t rejected_request_id = 0U;
  std::uint8_t rejected_kind = 0U;
  std::uint8_t rejected_version = 0U;

  constexpr bool rejected() const {
    return rejection_error != protocol_v1::ErrorCode::kOk;
  }
};

Result decodeRequest(ByteView input, Request &request);

// Raw register evidence captured while the exact ADC_ETC schedule is
// configured but stopped. The final IRQ words are captured after the bounded
// completion-timing diagnostic has been stopped and acknowledged.
struct AdcTriggerHardwareEvidence {
  std::uint32_t ccm_cscmr1_configured = 0U;
  std::uint32_t ccm_ccgr1_configured = 0U;
  std::uint32_t ccm_ccgr2_configured = 0U;
  std::uint32_t pit_mcr_configured = 0U;
  std::uint32_t gpio_master_tctrl_configured = 0U;
  std::uint32_t pair_tctrl_configured = 0U;
  std::uint32_t adc_etc_ctrl_configured = 0U;
  std::array<std::uint32_t, 2U> trigger_ctrl_configured{};
  std::array<std::uint32_t, 2U> trigger_counter_configured{};
  std::array<std::uint32_t, 2U> chain_configured{};
  std::uint32_t done0_1_irq_final = 0U;
  std::uint32_t done2_err_irq_final = 0U;
  std::array<std::uint16_t, 2U> xbar_sel_configured{};
};

// The measured delta below is conversion-completion status timing. It
// cross-checks the programmed digital phase but does not claim to measure the
// analog aperture at either ADC input.
struct AdcTriggerMetadata {
  std::uint16_t configuration_flags = 0U;
  std::uint32_t error_flags = 0U;
  std::uint32_t pit_clock_hz = protocol_v1::kAdcTriggerPitClockHz;
  std::uint32_t dwt_clock_hz = input_experiment::kCpuHz;
  std::uint32_t gpio_master_rate_hz =
      protocol_v1::kAdcTriggerGpioMasterRateHz;
  std::uint32_t pair_rate_hz = protocol_v1::kAdcTriggerPairRateHz;
  std::uint32_t ipg_clock_hz = input_experiment::kIpgHz;
  std::uint8_t gpio_master_pit_channel =
      protocol_v1::kAdcTriggerGpioMasterPitChannel;
  std::uint8_t pair_pit_channel =
      protocol_v1::kAdcTriggerPairPitChannel;
  std::uint8_t gpio_master_pit_load =
      protocol_v1::kAdcTriggerGpioMasterPitLoad;
  std::uint8_t pair_pit_load = protocol_v1::kAdcTriggerPairPitLoad;
  std::uint8_t predivider = protocol_v1::kAdcTriggerPredivider;
  std::uint8_t chain_length = protocol_v1::kAdcTriggerChainLength;
  std::array<std::uint8_t, 2U> xbar_inputs{
      protocol_v1::kAdcTriggerXbarInputs[0],
      protocol_v1::kAdcTriggerXbarInputs[1]};
  std::array<std::uint8_t, 2U> xbar_outputs{
      protocol_v1::kAdcTriggerXbarOutputs[0],
      protocol_v1::kAdcTriggerXbarOutputs[1]};
  std::array<std::uint8_t, 2U> trigger_queues{
      protocol_v1::kAdcTriggerQueues[0],
      protocol_v1::kAdcTriggerQueues[1]};
  std::array<std::uint16_t, 2U> initial_delays{
      input_experiment::scaleIpg(protocol_v1::kAdcTriggerInitialDelays[0]),
      input_experiment::scaleIpg(protocol_v1::kAdcTriggerInitialDelays[1])};
  std::array<std::uint16_t, 2U> effective_delays{
      (input_experiment::scaleIpg(protocol_v1::kAdcTriggerInitialDelays[0]) + 1U),
      (input_experiment::scaleIpg(protocol_v1::kAdcTriggerInitialDelays[1]) + 1U)};
  std::uint16_t phase_ipg_cycles = input_experiment::scaleIpg(protocol_v1::kAdcTriggerPhaseIpgCycles);
  AdcTriggerHardwareEvidence evidence{};
  std::array<std::uint32_t, 2U> completion_counts{};
  std::uint32_t completion_delta_cycles = 0U;
  std::uint32_t completion_expected_delta_cycles =
      input_experiment::scaleDwt(protocol_v1::kAdcCompletionExpectedDwtCycles);
  std::uint32_t completion_tolerance_cycles =
      input_experiment::scaleDwt(protocol_v1::kAdcCompletionToleranceDwtCycles);
  std::uint32_t diagnostic_elapsed_cycles = 0U;
  std::uint32_t trigger_error_count = 0U;
};

// Shared INFO/STATUS view of the configuration actually written to the two
// ADC modules and the terminal result of each independently bounded
// calibration. Defaults describe the primary policy before initialization;
// they never claim that calibration has run.
struct AdcInitializationMetadata {
  std::uint8_t resolution_bits = protocol_v1::kAdcPrimaryResolutionBits;
  std::uint8_t container_bytes = protocol_v1::kAdcContainerBits / 8U;
  std::uint16_t code_min = protocol_v1::kAdcCodeMin;
  std::uint16_t code_max = 4095U;
  protocol_v1::AdcReference reference =
      protocol_v1::AdcReference::kVrefhVreflNominal3v3;
  protocol_v1::AdcClockSource clock_source =
      protocol_v1::AdcClockSource::kSynchronousIpg;
  std::uint8_t clock_divider = protocol_v1::kAdcClockDivider;
  std::uint8_t hardware_average_count =
      protocol_v1::kAdcHardwareAverageCount;
  std::uint16_t reference_mv_nominal =
      protocol_v1::kAdcReferenceMvNominal;
  std::uint16_t input_min_mv_nominal =
      protocol_v1::kAdcInputMinMvNominal;
  std::uint16_t input_max_mv_nominal =
      protocol_v1::kAdcInputMaxMvNominal;
  std::uint8_t sample_time_adck = protocol_v1::kAdcSampleTimeAdck;
  std::uint8_t conversion_mode = 2U;
  std::uint16_t configuration_flags =
      static_cast<std::uint16_t>(
          protocol_v1::AdcConfigurationFlag::kNoHardwareAveraging) |
      static_cast<std::uint16_t>(
          protocol_v1::AdcConfigurationFlag::kHighSpeed) |
      static_cast<std::uint16_t>(
          protocol_v1::AdcConfigurationFlag::kShortestSample) |
      static_cast<std::uint16_t>(
          protocol_v1::AdcConfigurationFlag::kPrimary12Bit);
  std::array<protocol_v1::AdcCalibrationState, 2U> calibration_states{
      protocol_v1::AdcCalibrationState::kNotRun,
      protocol_v1::AdcCalibrationState::kNotRun,
  };
  std::array<std::uint8_t, 2U> pins{protocol_v1::kAdcPins[0],
                                    protocol_v1::kAdcPins[1]};
  std::array<std::uint8_t, 2U> peripherals{
      protocol_v1::kAdcPeripherals[0], protocol_v1::kAdcPeripherals[1]};
  std::array<std::uint8_t, 2U> channels{protocol_v1::kAdcChannels[0],
                                        protocol_v1::kAdcChannels[1]};
  std::uint32_t ipg_clock_hz = input_experiment::kIpgHz;
  std::uint32_t adc_clock_hz = input_experiment::kAdcHz;
  std::uint32_t calibration_deadline_us =
      protocol_v1::kAdcCalibrationDeadlineUs;
  std::array<std::uint32_t, 2U> calibration_cycles{};
  std::uint32_t initialization_error_flags = 0U;
  AdcTriggerMetadata trigger{};
};

// Protocol-v2 appends this generated, fixed-resource description after the
// complete protocol-v1 INFO prefix. Values describe actual target ownership;
// ordering is eDMA bus-service priority and is not a pad-aperture claim.
struct AuxiliaryInfoMetadata {
  protocol_v2::RateProfile selected_rate_profile =
      protocol_v2::kDefaultRateProfile;
  protocol_v2::AuxBankMode applied_aux_bank_mode =
      protocol_v2::kDefaultAuxBankMode;
  std::uint8_t gpio_item_bytes = 1U;
  std::array<std::uint8_t, 8U> pins{
      protocol_v2::kAuxGpioPinsByBit[0],
      protocol_v2::kAuxGpioPinsByBit[1],
      protocol_v2::kAuxGpioPinsByBit[2],
      protocol_v2::kAuxGpioPinsByBit[3],
      protocol_v2::kAuxGpioPinsByBit[4],
      protocol_v2::kAuxGpioPinsByBit[5],
      protocol_v2::kAuxGpioPinsByBit[6],
      protocol_v2::kAuxGpioPinsByBit[7]};
  std::array<std::uint8_t, 8U> port_bits{
      protocol_v2::kAuxGpioPortBitsByWireBit[0],
      protocol_v2::kAuxGpioPortBitsByWireBit[1],
      protocol_v2::kAuxGpioPortBitsByWireBit[2],
      protocol_v2::kAuxGpioPortBitsByWireBit[3],
      protocol_v2::kAuxGpioPortBitsByWireBit[4],
      protocol_v2::kAuxGpioPortBitsByWireBit[5],
      protocol_v2::kAuxGpioPortBitsByWireBit[6],
      protocol_v2::kAuxGpioPortBitsByWireBit[7]};
};

struct InfoResponse {
  protocol_v1::DeviceState device_state = protocol_v1::DeviceState::kIdle;
  std::uint8_t supported_stream_mask = 0U;
  std::uint8_t supported_source_mask = 0U;
  std::uint32_t supported_checksum_mask =
      protocol_v1::kSupportedChecksumMask;
  std::uint32_t capability_bits = 0U;
  std::uint32_t timestamp_hz = protocol_v1::kTimestampHz;
  std::uint32_t data_frame_bytes =
      static_cast<std::uint32_t>(protocol_v1::kDataFrameBytes);
  std::uint32_t max_control_frame_bytes =
      static_cast<std::uint32_t>(protocol_v1::kMaxControlFrameBytes);
  std::uint32_t adc_pair_rate_hz = protocol_v1::kAdcPairRateHz;
  std::uint32_t gpio_sample_rate_hz = protocol_v1::kGpioSampleRateHz;
  std::uint16_t adc_pair_period_ticks =
      static_cast<std::uint16_t>(protocol_v1::kAdcPairPeriodTicks);
  std::uint16_t adc1_phase_ticks =
      static_cast<std::uint16_t>(protocol_v1::kAdc1PhaseTicks);
  std::uint16_t gpio_sample_period_ticks =
      static_cast<std::uint16_t>(protocol_v1::kGpioSamplePeriodTicks);
  protocol_v1::ChecksumAlgorithm data_checksum_algorithm =
      protocol_v1::kDefaultChecksumAlgorithm;
  std::array<std::uint8_t, protocol_v1::kInfoResponseGpioPinMapCount>
      gpio_pin_map{};
  std::uint32_t hardware_serial = 0U;
  std::uint8_t firmware_version_major = 0U;
  std::uint8_t firmware_version_minor = 0U;
  std::uint8_t firmware_version_patch = 0U;
  protocol_v1::BoardId board_id = protocol_v1::BoardId::kSimulator;
  protocol_v1::McuId mcu_id = protocol_v1::McuId::kSimulated;
  std::array<std::uint8_t, protocol_v1::kInfoResponseBuildIdCount> build_id{};
  std::uint8_t gpio_packed_width_bits = protocol_v1::kGpioPackedWidthBits;
  std::uint8_t gpio_raw_ring_depth = protocol_v1::kGpioRawRingDepth;
  std::uint8_t gpio_packed_ring_depth = protocol_v1::kGpioPackedRingDepth;
  protocol_v1::GpioCaptureDiagnosticMode gpio_capture_diagnostic_mode =
      protocol_v1::GpioCaptureDiagnosticMode::kNonDrivingCapture;
  std::uint16_t gpio_capture_diagnostic_flags = 0U;
  std::uint32_t gpio_raw_samples_per_buffer =
      protocol_v1::kGpioRawSamplesPerBuffer;
  std::uint32_t gpio_raw_ring_bytes = protocol_v1::kGpioRawRingBytes;
  std::uint32_t gpio_packed_ring_bytes = protocol_v1::kGpioPackedRingBytes;
  std::uint16_t gpio_packet_buffer_count =
      protocol_v1::kGpioPacketBufferCount;
  std::uint8_t gpio_pit_channel = protocol_v1::kGpioPitChannel;
  std::uint8_t gpio_xbar_input = protocol_v1::kGpioXbarInput;
  std::uint8_t gpio_xbar_output = protocol_v1::kGpioXbarOutput;
  std::uint8_t gpio_edma_channel = protocol_v1::kGpioEdmaChannel;
  std::uint8_t gpio_dmamux_source = protocol_v1::kGpioDmamuxSource;
  std::uint8_t gpio_edma_priority = protocol_v1::kGpioEdmaPriority;
  std::uint8_t gpio_xbar_active_edge = protocol_v1::kGpioXbarActiveEdge;
  AdcInitializationMetadata adc{};
  Configuration applied_configuration{};
  std::uint16_t supported_configuration_mask =
      protocol_v1::kSupportedConfigurationMask;
  std::uint16_t data_payload_bytes = protocol_v1::kDataPayloadBytes;
  std::uint16_t adc_pairs_per_frame = protocol_v1::kAdcPairsPerFrame;
  std::uint16_t gpio_samples_per_frame = protocol_v1::kGpioSamplesPerFrame;
  std::uint32_t frame_coverage_ticks = protocol_v1::kFrameCoverageTicks;
  std::uint8_t adc_dma_ring_depth = protocol_v1::kAdcDmaRingDepth;
  std::uint8_t adc_pair_bytes = protocol_v1::kAdcPairBytes;
  std::array<std::uint8_t, 2U> adc_edma_channels{
      protocol_v1::kAdcEdmaChannels[0], protocol_v1::kAdcEdmaChannels[1]};
  std::array<std::uint8_t, 2U> adc_edma_priorities{
      protocol_v1::kAdcEdmaPriorities[0],
      protocol_v1::kAdcEdmaPriorities[1]};
  std::array<std::uint8_t, 2U> adc_dmamux_sources{
      protocol_v1::kAdcDmamuxSources[0],
      input_experiment::kAdc1DmamuxSource};
  std::uint8_t adc_dma_irq_priority = protocol_v1::kAdcDmaIrqPriority;
  std::uint8_t gpio_dma_irq_priority = protocol_v1::kGpioDmaIrqPriority;
  std::uint16_t adc_pairs_per_buffer = protocol_v1::kAdcPairsPerBuffer;
  std::uint32_t adc_dma_ring_bytes = protocol_v1::kAdcDmaRingBytes;
  std::uint16_t packet_buffer_count = protocol_v1::kPacketBufferCount;
  std::uint16_t packet_primary_count = protocol_v1::kPacketPrimaryCount;
  std::uint16_t packet_reserve_count = protocol_v1::kPacketReserveCount;
  std::uint16_t packet_ready_queue_capacity =
      protocol_v1::kPacketReadyQueueCapacity;
  std::uint16_t packet_transmit_queue_capacity =
      protocol_v1::kPacketTransmitQueueCapacity;
  std::uint8_t command_queue_capacity =
      protocol_v1::kCommandQueueCapacity;
  std::uint8_t response_queue_capacity =
      protocol_v1::kResponseQueueCapacity;
  std::uint32_t nominal_payload_bytes_per_second_per_stream =
      protocol_v1::kNominalPayloadBytesPerSecondPerStream;
  std::uint32_t nominal_framed_bytes_per_second_per_stream =
      protocol_v1::kNominalFramedBytesPerSecondPerStream;
  AuxiliaryInfoMetadata auxiliary{};
};

struct StreamTelemetry {
  std::uint64_t frames_generated = 0U;
  std::uint64_t items_generated = 0U;
  std::uint64_t frames_framed = 0U;
  std::uint64_t items_framed = 0U;
  std::uint64_t items_emitted = 0U;
  std::uint64_t frames_transmitted = 0U;
  std::uint64_t items_transmitted = 0U;
  std::uint64_t frames_dropped = 0U;
  std::uint64_t frames_evicted = 0U;
  std::uint64_t frames_evicted_after_promotion = 0U;
  std::uint64_t frames_dropped_after_framing = 0U;
  std::uint64_t frames_dropped_after_promotion = 0U;
  std::uint64_t payload_bytes_produced = 0U;
  std::uint64_t payload_bytes_framed = 0U;
  std::uint64_t payload_bytes_emitted = 0U;
  std::uint64_t payload_bytes_transmitted = 0U;
  std::uint64_t payload_bytes_dropped = 0U;
  std::uint64_t framed_bytes_framed = 0U;
  std::uint64_t framed_bytes_emitted = 0U;
  std::uint64_t framed_bytes_transmitted = 0U;
  std::uint16_t packet_ready_depth = 0U;
  std::uint16_t packet_transmit_depth = 0U;
  std::uint16_t packet_filling_depth = 0U;
  std::uint16_t packet_ready_high_water = 0U;
  std::uint16_t packet_transmit_high_water = 0U;
};

struct PacketTelemetry {
  std::uint16_t owned_depth = 0U;
  std::uint16_t ready_high_water = 0U;
  std::uint16_t transmit_high_water = 0U;
  std::uint64_t frames_promoted = 0U;
  std::uint64_t fairness_deferrals = 0U;
  std::uint64_t pressure_evictions = 0U;
  std::uint64_t capacity_drops_without_evictable_frame = 0U;
  std::uint64_t accounted_frame_skew = 0U;
  std::uint64_t data_payload_bytes_transmitted = 0U;
  std::uint64_t data_framed_bytes_transmitted = 0U;
  std::uint32_t pool_exhaustions = 0U;
  std::uint32_t invalid_operations = 0U;
  std::uint32_t encoding_rejections = 0U;
  std::uint32_t ready_queue_rejections = 0U;
  std::uint32_t transmit_queue_rejections = 0U;
};

struct FirmwareDiagnosticTelemetry {
  std::uint32_t commands_accepted = 0U;
  std::uint32_t commands_rejected = 0U;
  std::uint32_t bad_checksums = 0U;
  std::uint32_t bad_lengths = 0U;
  std::uint32_t bad_types = 0U;
  std::uint32_t bad_versions = 0U;
  std::uint32_t bad_flags = 0U;
  std::uint32_t bad_payloads = 0U;
  std::uint32_t bad_request_ids = 0U;
  std::uint32_t timeouts = 0U;
  std::uint32_t partial_usb_writes = 0U;
  std::uint32_t state_errors = 0U;
};

struct UsbTelemetry {
  std::uint32_t short_capacity_deferrals = 0U;
  std::uint32_t rx_stall_events = 0U;
  std::uint32_t tx_stall_events = 0U;
  std::uint32_t io_errors = 0U;
  std::uint32_t responses_queued = 0U;
  std::uint32_t responses_completed = 0U;
  std::uint32_t response_queue_rejections = 0U;
  std::uint32_t response_reservations_abandoned = 0U;
  std::uint16_t command_queue_depth = 0U;
  std::uint16_t response_queue_depth = 0U;
  std::uint16_t lower_priority_queue_depth = 0U;
  std::uint16_t command_queue_high_water = 0U;
  std::uint16_t response_queue_high_water = 0U;
  std::uint16_t active_frame_bytes_sent = 0U;
  std::uint16_t active_frame_size = 0U;
};

// Protocol-v2 STATUS extension. The retained v1 prefix projects joined
// logical GPIO instants; this block exposes each DMA bank and the pairing
// barrier independently for exact conservation checks.
struct AuxiliaryGpioTelemetry {
  std::array<std::uint64_t, 2U> bank_major_loops{};
  std::array<std::uint64_t, 2U> bank_samples_captured{};
  std::array<std::uint32_t, 2U> bank_ring_overruns{};
  std::array<std::uint32_t, 2U> bank_stale_completions{};
  std::uint64_t paired_major_loops = 0U;
  std::uint64_t buffers_completed = 0U;
  std::uint64_t buffers_acquired = 0U;
  std::uint64_t buffers_released = 0U;
  std::uint64_t samples_captured = 0U;
  std::uint64_t samples_joined = 0U;
  std::uint64_t samples_delivered = 0U;
  std::uint64_t samples_lost = 0U;
  std::uint64_t raw_ring_overruns = 0U;
  std::uint64_t generation_skew_events = 0U;
  std::uint64_t generation_skew_samples = 0U;
  std::uint64_t canceled_generations = 0U;
  std::uint64_t cancellation_samples = 0U;
  std::uint64_t stop_tail_samples = 0U;
  std::uint32_t timestamp_mismatches = 0U;
  std::uint32_t count_mismatches = 0U;
  std::uint32_t destination_mismatches = 0U;
  std::uint32_t schedule_exhaustions = 0U;
  std::uint32_t stale_completions = 0U;
  std::uint32_t cache_dma_discards = 0U;
  std::uint32_t cache_cpu_invalidations = 0U;
  std::uint32_t hardware_errors = 0U;
  std::uint32_t invariant_errors = 0U;
  std::uint32_t resource_conflicts = 0U;
  std::uint32_t start_errors = 0U;
  std::uint32_t stop_errors = 0U;
  std::uint32_t stale_dma_completions = 0U;
  std::array<std::uint16_t, 2U> ready_depth{};
  std::array<std::uint16_t, 2U> ready_high_water{};
};

struct StatusResponse {
  protocol_v1::DeviceState device_state = protocol_v1::DeviceState::kIdle;
  Configuration configuration{};
  std::uint64_t adc_frames_emitted = 0U;
  std::uint64_t gpio_frames_emitted = 0U;
  std::uint64_t adc_items_dropped = 0U;
  std::uint64_t gpio_items_dropped = 0U;
  std::uint32_t parser_errors = 0U;
  std::uint32_t transport_errors = 0U;
  std::uint32_t stats_generation = 1U;
  std::uint64_t gpio_samples_captured = 0U;
  std::uint64_t gpio_samples_packed = 0U;
  std::uint64_t gpio_samples_framed = 0U;
  std::uint64_t gpio_samples_transmitted = 0U;
  std::uint64_t gpio_raw_samples_lost = 0U;
  std::uint64_t gpio_packer_samples_dropped = 0U;
  std::uint64_t gpio_raw_ring_overruns = 0U;
  std::uint64_t gpio_dma_major_loops = 0U;
  std::uint64_t gpio_buffers_completed = 0U;
  std::uint64_t gpio_buffers_acquired = 0U;
  std::uint64_t gpio_buffers_released = 0U;
  std::uint64_t gpio_samples_delivered = 0U;
  std::uint64_t gpio_stop_samples_discarded = 0U;
  std::uint64_t gpio_frames_produced = 0U;
  std::uint64_t gpio_samples_produced = 0U;
  std::uint64_t gpio_frames_packed = 0U;
  std::uint64_t gpio_duplicate_samples_ignored = 0U;
  std::uint16_t gpio_raw_ready_depth = 0U;
  std::uint16_t gpio_raw_ready_high_water = 0U;
  std::uint16_t gpio_packed_ready_depth = 0U;
  std::uint16_t gpio_packed_ready_high_water = 0U;
  std::uint16_t packet_ready_depth = 0U;
  std::uint16_t packet_transmit_depth = 0U;
  std::uint16_t packet_owned_high_water = 0U;
  std::uint16_t gpio_processing_cpu_basis_points = 0U;
  std::uint32_t gpio_hardware_errors = 0U;
  std::uint32_t gpio_raw_invariant_errors = 0U;
  std::uint32_t gpio_packer_source_errors = 0U;
  std::uint32_t gpio_packer_pipeline_errors = 0U;
  std::uint32_t gpio_packer_chronology_errors = 0U;
  std::uint32_t gpio_resource_conflicts = 0U;
  std::uint32_t gpio_start_errors = 0U;
  std::uint32_t gpio_stop_errors = 0U;
  std::uint32_t gpio_stale_dma_completions = 0U;
  std::uint32_t gpio_cache_dma_discards = 0U;
  std::uint32_t gpio_cache_cpu_invalidations = 0U;
  AdcInitializationMetadata adc{};
  std::uint64_t adc0_dma_major_loops = 0U;
  std::uint64_t adc1_dma_major_loops = 0U;
  std::uint64_t adc0_dma_results = 0U;
  std::uint64_t adc1_dma_results = 0U;
  std::uint64_t adc_paired_major_loops = 0U;
  std::uint64_t adc_buffers_completed = 0U;
  std::uint64_t adc_buffers_acquired = 0U;
  std::uint64_t adc_buffers_released = 0U;
  std::uint64_t adc_pairs_captured = 0U;
  std::uint64_t adc_pairs_delivered = 0U;
  std::uint64_t adc_pairs_framed = 0U;
  std::uint64_t adc_pairs_transmitted = 0U;
  std::uint64_t adc_raw_pairs_lost = 0U;
  std::uint64_t adc_stop_pairs_discarded = 0U;
  std::uint64_t adc_incomplete_conversions = 0U;
  std::uint64_t adc_overwritten_conversions = 0U;
  std::uint64_t adc_raw_ring_overruns = 0U;
  std::uint64_t adc_incomplete_buffers = 0U;
  std::uint32_t adc_cache_dma_discards = 0U;
  std::uint32_t adc_cache_cpu_invalidations = 0U;
  std::uint16_t adc_raw_ready_depth = 0U;
  std::uint16_t adc_raw_ready_high_water = 0U;
  std::uint32_t adc_etc_error_events = 0U;
  std::uint32_t adc_etc_error_flags = 0U;
  std::uint32_t adc_dma_error_events = 0U;
  std::uint32_t adc_completion_mismatches = 0U;
  std::uint32_t adc_destination_mismatches = 0U;
  std::uint32_t adc_schedule_exhaustions = 0U;
  std::uint32_t adc_raw_invariant_errors = 0U;
  std::uint32_t adc_stale_completions = 0U;
  std::uint32_t adc_resource_conflicts = 0U;
  std::uint32_t adc_start_errors = 0U;
  std::uint32_t adc_stop_errors = 0U;
  std::uint32_t adc_stale_interrupts = 0U;
  std::uint32_t adc_packer_source_errors = 0U;
  std::uint32_t adc_packer_pipeline_errors = 0U;
  std::uint32_t adc_packer_chronology_errors = 0U;
  std::uint64_t adc_frames_consumed = 0U;
  std::uint64_t adc_pairs_consumed = 0U;
  std::uint64_t adc_raw_gap_pairs = 0U;
  std::uint64_t adc_raw_drop_pairs_projected = 0U;
  std::uint64_t gpio_raw_drop_samples_projected = 0U;
  std::uint64_t gpio_packer_drop_samples_projected = 0U;
  std::array<StreamTelemetry, 2U> streams{};
  PacketTelemetry packet{};
  FirmwareDiagnosticTelemetry diagnostics{};
  UsbTelemetry usb{};
  AuxiliaryGpioTelemetry auxiliary_gpio{};
};

struct ChecksumBenchmarkResponse {
  ChecksumBenchmarkRequest request{};
  std::uint32_t buffer_bytes = 0U;
  std::uint32_t cycle_counter_hz = 0U;
  std::uint32_t timer_overhead_cycles = 0U;
  std::uint32_t implementation_code_bytes = 0U;
  std::uint32_t table_bytes = 0U;
  std::uint32_t working_ram_bytes = 0U;
  std::uint32_t deterministic_digest = 0U;
  std::uint64_t processed_bytes = 0U;
  std::uint64_t raw_checksum_cycles = 0U;
  std::uint64_t net_checksum_cycles = 0U;
  std::uint64_t cache_setup_cycles = 0U;
  std::uint32_t min_batch_cycles = 0U;
  std::uint32_t max_batch_cycles = 0U;
  std::uint32_t cycles_per_byte_q16 = 0U;
  std::uint32_t mb_per_second_q16 = 0U;
  std::uint32_t projected_cpu_percent_q16 = 0U;
  std::uint32_t target_framed_bytes_per_second =
      protocol_v1::kChecksumBenchmarkTargetFramedBytesPerSecond;
};

// Read-only register and count evidence from one bounded, IDLE-only
// PIT/XBARA/eDMA clock measurement. Configuration fields are captured while
// armed; terminal fields are captured after the trigger has been stopped.
struct GpioClockDiagnosticResponse {
  std::uint32_t configured_rate_hz = 0U;
  std::uint32_t production_rate_hz =
      protocol_v1::kGpioClockProductionRateHz;
  std::uint32_t pit_clock_hz = protocol_v1::kGpioClockPitHz;
  std::uint32_t pit_load_value = 0U;
  std::uint32_t requested_event_count = 0U;
  std::uint32_t scheduled_event_count = 0U;
  std::uint32_t dma_sample_count = 0U;
  std::uint32_t dwt_counter_hz = 0U;
  std::uint32_t dwt_elapsed_cycles = 0U;
  std::uint32_t hardware_error_flags = 0U;
  std::uint32_t ccm_cscmr1_configured = 0U;
  std::uint32_t ccm_ccgr1_configured = 0U;
  std::uint32_t ccm_ccgr2_configured = 0U;
  std::uint32_t ccm_ccgr5_configured = 0U;
  std::uint32_t pit_mcr_configured = 0U;
  std::uint32_t pit_ldval_configured = 0U;
  std::uint32_t pit_cval_final = 0U;
  std::uint32_t pit_tctrl_configured = 0U;
  std::uint32_t pit_tflg_final = 0U;
  std::uint16_t xbar_sel_configured = 0U;
  std::uint16_t xbar_ctrl_configured = 0U;
  std::uint32_t dmamux_chcfg_configured = 0U;
  std::uint32_t dma_cr_configured = 0U;
  std::uint32_t dma_es_final = 0U;
  std::uint32_t dma_erq_configured = 0U;
  std::uint32_t dma_err_final = 0U;
  std::uint32_t dma_hrs_final = 0U;
  std::uint32_t tcd_saddr = 0U;
  std::uint32_t tcd_daddr = 0U;
  std::uint32_t tcd_nbytes = 0U;
  std::uint32_t last_sample_word = 0U;
  std::uint16_t tcd_citer_final = 0U;
  std::uint16_t tcd_biter = 0U;
  std::uint16_t tcd_csr_final = 0U;
  std::uint16_t tcd_attr = 0U;
  std::uint8_t pit_channel = 0U;
  std::uint8_t xbar_input = 0U;
  std::uint8_t xbar_output = 0U;
  std::uint8_t edma_channel = 0U;
  std::uint8_t dmamux_source = 0U;
  std::uint8_t edma_priority = 0U;
  std::uint16_t tcd_soff = 0U;
};

// Bounded evidence from the safe, IDLE-only GPIO capture diagnostic. Fixture
// declaration fields are byte-for-byte policy metadata and never authorize a
// host request to drive pins.
struct GpioCaptureDiagnosticResponse {
  protocol_v1::GpioCaptureDiagnosticMode mode =
      protocol_v1::GpioCaptureDiagnosticMode::kNonDrivingCapture;
  std::uint8_t metadata_kind = 0U;
  std::uint8_t drive_safety = 0U;
  std::uint8_t stimulus_kind = 0U;
  std::uint32_t fixture_identity = 0U;
  std::uint32_t stimulus_identity = 0U;
  std::uint32_t hardware_error_flags = 0U;
  std::uint32_t diagnostic_flags = 0U;
  std::uint32_t dwt_counter_hz = 0U;
  std::uint32_t dwt_elapsed_cycles = 0U;
  std::uint64_t dma_samples_captured = 0U;
  std::uint32_t complete_samples_retained = 0U;
  std::uint32_t samples_analyzed = 0U;
  std::uint32_t stopped_partial_samples = 0U;
  std::uint32_t raw_word_and = 0U;
  std::uint32_t raw_word_or = 0U;
  std::uint32_t observed_transitions = 0U;
  std::uint16_t mapping_values_checked = 0U;
  std::uint16_t mapping_failures = 0U;
  std::uint16_t unstable_samples = 0U;
  std::uint8_t packed_value_and = 0U;
  std::uint8_t packed_value_or = 0U;
  std::uint8_t first_packed_value = 0U;
  std::uint8_t last_packed_value = 0U;
  std::uint32_t gpr27_before = 0U;
  std::uint32_t gpr27_configured = 0U;
  std::uint32_t gpr27_after = 0U;
  std::uint32_t gpio2_gdir_before = 0U;
  std::uint32_t gpio2_gdir_configured = 0U;
  std::uint32_t gpio2_gdir_after = 0U;
  std::uint32_t gpio2_psr_before = 0U;
  std::uint32_t gpio2_psr_configured = 0U;
  std::uint32_t gpio2_psr_after = 0U;
  std::uint32_t pit_ldval_configured = 0U;
  std::uint32_t pit_tctrl_configured = 0U;
  std::uint32_t dmamux_chcfg_configured = 0U;
  std::uint32_t dma_erq_configured = 0U;
  std::uint32_t dma_err_final = 0U;
  std::uint16_t tcd_citer_configured = 0U;
  std::uint16_t tcd_biter_configured = 0U;
  std::uint16_t tcd_csr_configured = 0U;
  std::uint8_t edma_priority_configured = 0U;
  std::uint32_t analysis_sample_limit =
      protocol_v1::kGpioCaptureDiagnosticAnalysisSamples;
  std::uint8_t bank_count = 1U;
  protocol_v2::AuxBankMode aux_bank_mode =
      protocol_v2::AuxBankMode::kDisabled;
  protocol_v2::RateProfile selected_rate_profile =
      protocol_v2::kDefaultRateProfile;
  bool aux_electrically_unstimulated = false;
  bool aux_external_transition_checks_run = false;
  std::uint32_t configured_rate_hz = protocol_v1::kGpioSampleRateHz;
  std::uint32_t aux_hardware_error_flags = 0U;
  std::uint32_t aux_diagnostic_flags = 0U;
  std::uint64_t aux_dma_samples_captured = 0U;
  std::uint32_t aux_complete_samples_retained = 0U;
  std::uint32_t aux_samples_analyzed = 0U;
  std::uint32_t aux_stopped_partial_samples = 0U;
  std::uint32_t aux_raw_word_and = 0U;
  std::uint32_t aux_raw_word_or = 0U;
  std::uint32_t aux_observed_transitions = 0U;
  std::uint8_t aux_packed_value_and = 0U;
  std::uint8_t aux_packed_value_or = 0U;
  std::uint8_t aux_first_packed_value = 0U;
  std::uint8_t aux_last_packed_value = 0U;
  std::uint32_t gpr26_before = 0U;
  std::uint32_t gpr26_configured = 0U;
  std::uint32_t gpr26_after = 0U;
  std::uint32_t gpio1_gdir_before = 0U;
  std::uint32_t gpio1_gdir_configured = 0U;
  std::uint32_t gpio1_gdir_after = 0U;
  std::uint32_t gpio1_psr_before = 0U;
  std::uint32_t gpio1_psr_configured = 0U;
  std::uint32_t gpio1_psr_after = 0U;
  std::uint32_t aux_dmamux_chcfg_configured = 0U;
  std::uint32_t aux_dma_erq_configured = 0U;
  std::uint32_t aux_dma_err_final = 0U;
  std::uint16_t aux_tcd_citer_configured = 0U;
  std::uint16_t aux_tcd_biter_configured = 0U;
  std::uint16_t aux_tcd_csr_configured = 0U;
  std::uint8_t aux_edma_priority_configured = 0U;
  std::array<std::uint32_t, 2U> cache_dma_discards{};
  std::array<std::uint32_t, 2U> cache_cpu_invalidations{};
};

// Fill processed-byte and fixed-point derived fields from the raw measurement.
// Returns false on an invalid request, zero nonempty work, or integer overflow.
bool populateChecksumBenchmarkMetrics(ChecksumBenchmarkResponse &response);

Result encodeRuntimeHealthResponse(const Request &request, std::uint32_t run_id,
                                   health::Reading reading, ControlFrame &output);
Result encodeTemperatureResponse(const Request &request, std::uint32_t run_id,
                                 temperature::Reading reading, ControlFrame &output);
Result encodeInfoResponse(const Request &request, std::uint32_t run_id,
                          const InfoResponse &response, ControlFrame &output);
Result encodeConfigureResponse(const Request &request, std::uint32_t run_id,
                               const Configuration &configuration,
                               ControlFrame &output);
Result encodeStartResponse(const Request &request, std::uint32_t run_id,
                           const Configuration &configuration,
                           ControlFrame &output);
Result encodeStatusResponse(const Request &request, std::uint32_t run_id,
                            const StatusResponse &response,
                            ControlFrame &output);
Result encodeStopResponse(const Request &request, std::uint32_t run_id,
                          ControlFrame &output);
Result encodeResetStatsResponse(const Request &request, std::uint32_t run_id,
                                std::uint32_t stats_generation,
                                ControlFrame &output);
Result encodePingResponse(const Request &request, std::uint32_t run_id,
                          ControlFrame &output);
Result encodeChecksumBenchmarkResponse(
    const Request &request, std::uint32_t run_id,
    const ChecksumBenchmarkResponse &response, ControlFrame &output);
Result encodeGpioClockDiagnosticResponse(
    const Request &request, std::uint32_t run_id,
    const GpioClockDiagnosticResponse &response, ControlFrame &output);
Result encodeGpioCaptureDiagnosticResponse(
    const Request &request, std::uint32_t run_id,
    const GpioCaptureDiagnosticResponse &response, ControlFrame &output);
Result encodeTypedErrorResponse(const Request &request, std::uint32_t run_id,
                                protocol_v1::ErrorCode error,
                                ControlFrame &output);
Result encodeRejectedFrameResponse(std::uint32_t request_id,
                                   std::uint8_t rejected_kind,
                                   std::uint8_t rejected_version,
                                   protocol_v1::ErrorCode error,
                                   ControlFrame &output,
                                   std::uint32_t run_id = 0U);

inline constexpr std::size_t kMagicBytes = sizeof(std::uint32_t);
inline constexpr std::size_t kCommandParserStorageBytes =
    protocol_v3::kMaxCommandFrameBytes + kMagicBytes - 1U;

struct ParserCounters {
  std::uint64_t bytes_received = 0U;
  std::uint64_t bytes_discarded = 0U;
  std::uint32_t commands_accepted = 0U;
  std::uint32_t candidates_rejected = 0U;
  std::uint32_t bad_versions = 0U;
  std::uint32_t bad_kinds = 0U;
  std::uint32_t bad_flags = 0U;
  std::uint32_t bad_lengths = 0U;
  std::uint32_t bad_checksums = 0U;
  std::uint32_t bad_payloads = 0U;
  std::uint32_t bad_request_ids = 0U;
  std::uint32_t unsupported_checksums = 0U;
  std::uint32_t resynchronizations = 0U;
  std::size_t buffered_bytes = 0U;
  std::size_t high_water_mark = 0U;
};

struct FeedResult {
  std::size_t consumed = 0U;
  bool command_ready = false;
  bool rejection_ready = false;
};

class IncrementalCommandParser {
 public:
  FeedResult feed(ByteView input, ParsedCommand &command);
  void reset();
  // Drop only session-local partial bytes while retaining lifetime parser
  // diagnostics. A DTR close/open boundary must not splice two hosts into one
  // command, but it must not erase evidence about the prior session either.
  void resetSession();
  ParserCounters counters() const;

 private:
  enum class DrainResult : std::uint8_t {
    kNone,
    kCommand,
    kRejection,
  };

  DrainResult drain(ParsedCommand &command);
  bool describeRejection(const Result &failure,
                         ParsedCommand &command) const;
  std::size_t findMagic() const;
  std::size_t partialMagicSuffix() const;
  void discard(std::size_t count);
  void recordFailure(const Result &failure);
  void updateHighWater();

  std::array<std::uint8_t, kCommandParserStorageBytes> buffer_{};
  std::size_t buffered_ = 0U;
  bool resynchronizing_ = false;
  ParserCounters counters_{};
};

static_assert(protocol_v1::kMaxCommandFrameBytes <=
              protocol_v1::kMaxControlFrameBytes);
static_assert(kCommandParserStorageBytes ==
              protocol_v3::kMaxCommandFrameBytes + 3U);

}  // namespace thingdaq::protocol
