// The pinned core initializes USB before construction. service() is bounded.
#include "src/firmware_runtime.h"
#include "src/adc_dma_capture_teensy.h"
#include "src/adc_initializer_teensy.h"
#include "src/adc_trigger_teensy.h"
#include "src/carrier_teensy.h"
#include "src/checksum_benchmark_teensy.h"
#include "src/gpio_clock_diagnostic_teensy.h"
#include "src/gpio_capture_diagnostic_teensy.h"
#include "src/gpio_raw_capture_teensy.h"
#include "src/gpio_batch_packer_teensy.h"
#include "src/gpio_dual_bank_capture_teensy.h"
#include "src/gpio_dual_bank_packer.h"
#include "src/teensy_clock.h"
#include "src/runtime_health.h"
#include "src/watchdog_teensy.h"
#include "src/teensy_usb.h"
#include "src/variable_rate_scheduler_teensy.h"
namespace {
thingdaq::usb::TeensyAcquisitionByteStream acquisition_stream{};
DMAMEM thingdaq::packet::PacketBufferReserveStorage packet_storage_reserve{};
thingdaq::packet::PacketBufferStorage packet_storage{
    thingdaq::benchmark::teensyPacketPrimaryStorage(),
    packet_storage_reserve};
thingdaq::gpio_packer::GpioBatchPacker gpio_packer{
    thingdaq::gpio_capture::teensyRawCapture(),
    thingdaq::gpio_packer::teensyPackedBufferStorage(),
    &thingdaq::gpio_packer::teensyCycleCounter()};
thingdaq::gpio_aux_packer::AuxiliaryBatchPacker aux_gpio_packer{
    thingdaq::gpio_join::teensyDualBankCapture(),
    &thingdaq::gpio_packer::teensyCycleCounter()};
thingdaq::adc_packer::AdcFramePacker adc_packer{
    thingdaq::adc_capture::teensyAdcDmaCapture()};
thingdaq::clock::TeensyTickClock tick_clock{};
thingdaq::runtime::FirmwareRuntime firmware_runtime{
    acquisition_stream, packet_storage, tick_clock,
    thingdaq::synthetic::kBuildMode,
    &thingdaq::benchmark::teensyRunner(),
    &thingdaq::gpio_clock::teensyRunner(),
    &thingdaq::gpio_capture::teensyRawCapture(), &gpio_packer,
    &thingdaq::gpio_diagnostic::teensyRunner(),
    &thingdaq::adc::teensyInitializer(),
    &thingdaq::adc_trigger::teensyScheduler(),
    &thingdaq::adc_capture::teensyAdcDmaCapture(), &adc_packer,
    &thingdaq::variable_rate::teensyRateScheduler(),
    &thingdaq::gpio_join::teensyDualBankCapture(), &aux_gpio_packer,
    &thingdaq::temperature::readTeensy, &thingdaq::health::readTeensy};
}  // namespace

#if THINGDAQ_PATTERN
namespace thingdaq::pattern {
Cpu& cpu() { return benchmark::teensyPacketPrimaryStorage().playback; }
Dma& dmaStorage() { return packet_storage_reserve.playback; }
}
#endif

void setup() {
  thingdaq::gpio_join::initializeCarrier();
  // Both ADCs calibrate under a DWT deadline before BOOT completes.
  // Temporarily leave the watchdog uninitialized while the intermittent ADC
  // fault remains unresolved; see doc/results/watchdog-disabled-20260927.md.
  // (void)thingdaq::watchdog::begin();
  (void)firmware_runtime.begin(thingdaq::usb::hardwareSerialNumber(), &thingdaq::carrier::snapshot);
}

void loop() {
  (void)firmware_runtime.service();
#if defined(USB_THINGDAQ_COMPOSITE)
  thingdaq::usb::serviceSerialQueries(firmware_runtime);
#endif
  thingdaq::watchdog::refresh();
}
