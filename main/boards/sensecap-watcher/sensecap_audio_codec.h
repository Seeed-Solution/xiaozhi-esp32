#ifndef _SENSECAP_AUDIO_CODEC_H
#define _SENSECAP_AUDIO_CODEC_H

#include "audio_codec.h"
#include "config.h"

#include <array>
#include <cstddef>
#include <cstdint>
#include <mutex>
#include <esp_codec_dev.h>
#include <esp_codec_dev_defaults.h>

class SensecapAudioCodec : public AudioCodec {
private:
    std::mutex data_if_mutex_;
    const audio_codec_data_if_t* data_if_ = nullptr;
    const audio_codec_ctrl_if_t* out_ctrl_if_ = nullptr;
    const audio_codec_if_t* out_codec_if_ = nullptr;
    const audio_codec_ctrl_if_t* in_ctrl_if_ = nullptr;
    const audio_codec_if_t* in_codec_if_ = nullptr;
    const audio_codec_gpio_if_t* gpio_if_ = nullptr;

    esp_codec_dev_handle_t output_dev_ = nullptr;
    esp_codec_dev_handle_t input_dev_ = nullptr;
    gpio_num_t pa_pin_ = GPIO_NUM_NC;

#if WATCHER_EXPERIMENTAL_SW_LOOPBACK_AEC
    // Experimental software TX loopback AEC (Watcher has no ES8311->ES7243E hardware loopback).
    // Stop-loss rule: if PA nonlinear distortion causes poor on-device echo suppression, keep
    // WATCHER_EXPERIMENTAL_SW_LOOPBACK_AEC=0 and use short TTS (<3s) + knob interrupt + server AEC.
    static_assert(WATCHER_SW_LOOPBACK_DELAY_MS >= 0,
                  "WATCHER_SW_LOOPBACK_DELAY_MS must be non-negative");
    static_assert(WATCHER_SW_LOOPBACK_GAIN_DEN > 0,
                  "WATCHER_SW_LOOPBACK_GAIN_DEN must be positive");

    static constexpr size_t kLoopbackDelaySamples =
        (static_cast<size_t>(WATCHER_SW_LOOPBACK_DELAY_MS) * AUDIO_OUTPUT_SAMPLE_RATE) / 1000;
    static constexpr size_t kLoopbackRingCapacity = kLoopbackDelaySamples + 4096;
    static constexpr size_t kMicScratchFrames = 480;

    std::mutex input_mutex_;
    std::mutex output_mutex_;
    std::mutex loopback_mutex_;
    std::array<int16_t, kLoopbackRingCapacity> loopback_ring_{};
    size_t loopback_read_idx_ = 0;
    size_t loopback_write_idx_ = 0;
    size_t loopback_count_ = 0;
    bool loopback_primed_ = false;
    bool loopback_output_active_ = false;
    bool loopback_input_active_ = false;
    std::array<int16_t, kMicScratchFrames> mic_scratch_{};

    void ResetLoopbackBufferLocked();
    void PushLoopbackSamples(const int16_t* data, int samples);
    void PopLoopbackAndInterleave(int16_t* dest, const int16_t* mic, size_t frames);
#endif

    void CreateDuplexChannels(gpio_num_t mclk, gpio_num_t bclk, gpio_num_t ws, gpio_num_t dout, gpio_num_t din);

    virtual int Read(int16_t* dest, int samples) override;
    virtual int Write(const int16_t* data, int samples) override;

public:
    SensecapAudioCodec(void* i2c_master_handle, int input_sample_rate, int output_sample_rate,
        gpio_num_t mclk, gpio_num_t bclk, gpio_num_t ws, gpio_num_t dout, gpio_num_t din,
        gpio_num_t pa_pin, uint8_t es8311_addr, uint8_t es7210_addr, bool input_reference);
    virtual ~SensecapAudioCodec();

    virtual void Start() override;
    virtual void SetOutputVolume(int volume) override;
    virtual void EnableInput(bool enable) override;
    virtual void EnableOutput(bool enable) override;
};

#endif // _SENSECAP_AUDIO_CODEC_H
