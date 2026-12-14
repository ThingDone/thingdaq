#pragma once

#include <array>
#include <cstddef>
#include <cstdint>

#include "acquisition_controller.h"
#include "carrier.h"
#include "checksum_benchmark.h"
#include "control_state.h"
#include "gpio_capture_diagnostic.h"
#include "gpio_clock_diagnostic.h"
#include "packet_buffer_pipeline.h"
#include "synthetic_source.h"
#include "usb_transport.h"
#include "vendor_session.h"

namespace thingdaq::runtime {

struct LoopReport : acquisition::Report {
  usb::ServiceReport receive{};
  usb::ServiceReport transmit_before_second_acquisition{};
  usb::ServiceReport transmit{};
  control::PendingEvents events{};
  packet::PromotionReport packet_promotion_before_second_acquisition{};
  packet::PromotionReport packet_promotion{};
  packet::OperationStatus packet_start_status =
      packet::OperationStatus::kNotRunning;
  synthetic::OperationStatus synthetic_start_status =
      synthetic::OperationStatus::kNotRunning;
  synthetic::ServiceReport synthetic{};
  bool command_dispatched = false;
  bool rejected_command_dispatched = false;
  bool response_queued = false;
  bool recovered_to_idle = false;
  bool response_reservation_abandoned = false;
  bool packet_run_started = false;
  bool synthetic_run_started = false;
  bool synthetic_production_stopped = false;
};

// Portable cooperative owner for the control plane, deterministic source, and
// packet pipeline. Member order is intentional: ControlState owns Statistics
// and PacketBufferPipeline owns the lower-priority source before FrameTransport
// stores either reference. The sketch supplies the clock, aligned storage,
// and core-derived serial at the BOOT boundary.
class FirmwareRuntime {
 public:
  FirmwareRuntime(usb::ByteStream &stream,
                  packet::PacketBufferStorage &packet_storage,
                  synthetic::TickClock &clock,
                  synthetic::Mode source_mode = synthetic::Mode::kRealtime,
                  benchmark::Runner *checksum_benchmark = nullptr,
                  gpio_clock::Runner *gpio_clock_diagnostic = nullptr,
                  gpio_capture::HardwareCapture *gpio_capture = nullptr,
                  gpio_packer::GpioBatchPacker *gpio_packer = nullptr,
                  gpio_diagnostic::Runner *gpio_capture_diagnostic = nullptr,
                  adc::Initializer *adc_initializer = nullptr,
                  adc_trigger::Scheduler *adc_trigger_scheduler = nullptr,
                  adc_capture::HardwareCapture *adc_capture = nullptr,
                  adc_packer::AdcFramePacker *adc_packer = nullptr,
                  variable_rate::Scheduler *rate_scheduler = nullptr,
                  gpio_join::HardwareCapture *aux_gpio_capture = nullptr,
                  gpio_aux_packer::AuxiliaryBatchPacker *aux_gpio_packer =
                      nullptr,
                  temperature::Reader temperature_reader = nullptr,
                  health::Reader health_reader = nullptr);

  bool begin(std::uint32_t hardware_serial,
             carrier::Reader carrier_reader = nullptr);
  LoopReport service();

  constexpr protocol_v1::DeviceState state() const {
    return control_.state();
  }
  constexpr std::uint32_t runId() const { return control_.runId(); }
  constexpr std::uint32_t hardwareSerial() const {
    return control_.hardwareSerial();
  }
  constexpr const stats::Statistics &statistics() const {
    return control_.statistics();
  }
  usb::TransportSnapshot transportSnapshot() const {
    return transport_.snapshot();
  }
  packet::PipelineSnapshot packetSnapshot() const {
    return packet_pipeline_.snapshot();
  }
  synthetic::Snapshot syntheticSnapshot() const {
    return synthetic_source_.snapshot();
  }
  bool physicalDrainPending() const {
    return acquisition_controller_.drainPending();
  }
  bool hasPendingTransmission() const {
    return transport_.hasPendingTransmission();
  }

 private:
  friend class SerialQueryPort;
  void populateQueryReadiness(const protocol::Request& request, control::DispatchReadiness& readiness);
  void answerSerialQuery(const protocol::ParsedCommand& command, control::RequestHistory& history,
                         protocol::ControlFrame& response);
  bool endAcquisitionSession(usb::SessionRunSummary &summary, LoopReport &report);
  void applyPendingEvents(const control::PendingEvents &events,
                          std::uint64_t now_ticks, LoopReport &report);
  void recoverResponsePath(const protocol::Request &request,
                           protocol::ControlFrame &response,
                           bool transport_already_recorded,
                           LoopReport &report);
  void recoverPhysicalFault(std::uint64_t now_ticks, LoopReport &report);
  void resetTransportStatisticsEpoch();
  void observeTransportQueueDepths();
  void publishPacketStatistics();
  bool dataPathQuiescent() const;
  static protocol::GpioCaptureDiagnosticResponse gpioDiagnosticResponse(
      const gpio_diagnostic::Runner &runner,
      const gpio_diagnostic::Snapshot &snapshot);

  control::ControlState control_{};
  packet::PacketBufferPipeline packet_pipeline_;
  synthetic::SyntheticSource synthetic_source_;
  synthetic::TickClock &clock_;
  usb::FrameTransport transport_;
  acquisition::Controller acquisition_controller_;
  benchmark::Runner *checksum_benchmark_ = nullptr;
  gpio_clock::Runner *gpio_clock_diagnostic_ = nullptr;
  gpio_diagnostic::Runner *gpio_capture_diagnostic_ = nullptr;
  temperature::Reader temperature_reader_ = nullptr;
  health::Reader health_reader_ = nullptr;
  carrier::Reader carrier_reader_ = nullptr;
  std::uint32_t packet_stats_generation_ = 0U;
  usb::TransportSnapshot transport_stats_baseline_{};
  std::size_t transport_command_queue_high_water_ = 0U;
  std::size_t transport_response_queue_high_water_ = 0U;
};

// CPU-owned OCRAM on the composite target. The first open initializes the
// parser and frame length before any reads of these NOLOAD objects.
struct SerialQueryBuffers {
  protocol::IncrementalCommandParser parser;
  protocol::ControlFrame response;
  std::array<std::uint8_t, 64> rx;
};

class SerialQueryPort {
 public:
  explicit SerialQueryPort(SerialQueryBuffers& buffers) : buffers_(buffers) {}
  // One bounded read, one dispatch and one bounded write per visit.
  void service(FirmwareRuntime& runtime, usb::ByteStream& stream, std::uint32_t generation);

 private:
  static constexpr std::size_t kTxBudget = 64;
  SerialQueryBuffers& buffers_;
  control::RequestHistory history_{};
  std::size_t rx_offset_ = 0, rx_size_ = 0, tx_offset_ = 0;
  std::uint32_t generation_ = 0;
  bool open_ = false;
};

}  // namespace thingdaq::runtime
