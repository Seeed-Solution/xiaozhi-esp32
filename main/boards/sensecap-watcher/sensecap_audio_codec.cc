#include "sensecap_audio_codec.h"
#include "remote_display.h"
#include "settings.h"

#include <algorithm>
#include <climits>
#include <cstring>
#include <esp_log.h>
#include <driver/i2c_master.h>
#include <driver/i2s_tdm.h>

static const char TAG[] = "SensecapAudioCodec";

#if WATCHER_EXPERIMENTAL_SW_LOOPBACK_AEC
static inline int16_t ScaleLoopbackSample(int16_t sample) {
#if WATCHER_SW_LOOPBACK_GAIN_NUM == WATCHER_SW_LOOPBACK_GAIN_DEN
    return sample;
#else
    int32_t scaled = (static_cast<int32_t>(sample) * WATCHER_SW_LOOPBACK_GAIN_NUM) /
                     WATCHER_SW_LOOPBACK_GAIN_DEN;
    if (scaled > INT16_MAX) {
        return INT16_MAX;
    }
    if (scaled < INT16_MIN) {
        return INT16_MIN;
    }
    return static_cast<int16_t>(scaled);
#endif
}
#endif

SensecapAudioCodec::SensecapAudioCodec(void* i2c_master_handle, int input_sample_rate, int output_sample_rate,
    gpio_num_t mclk, gpio_num_t bclk, gpio_num_t ws, gpio_num_t dout, gpio_num_t din,
    gpio_num_t pa_pin, uint8_t es8311_addr, uint8_t es7243e_addr, bool input_reference) {
    duplex_ = true; // 是否双工
#if WATCHER_EXPERIMENTAL_SW_LOOPBACK_AEC
    // Experimental software TX loopback provides an interleaved "MR" stream (ch0=mic, ch1=ref)
    // to AFE. Stop-loss rule: Watcher lacks ES8311->ES7243E hardware loopback; if PA nonlinear
    // distortion defeats on-device AEC, keep WATCHER_EXPERIMENTAL_SW_LOOPBACK_AEC=0 and use
    // short TTS (<3s) + knob interrupt + server AEC.
    (void)input_reference;
    input_reference_ = true;
    input_channels_ = 2;
#else
    input_reference_ = input_reference; // 是否使用参考输入，实现回声消除
    input_channels_ = input_reference_ ? 2 : 1; // 输入通道数
#endif
    input_sample_rate_ = input_sample_rate;
    output_sample_rate_ = output_sample_rate;

    CreateDuplexChannels(mclk, bclk, ws, dout, din);

    // Do initialize of related interface: data_if, ctrl_if and gpio_if
    audio_codec_i2s_cfg_t i2s_cfg = {
        .port = I2S_NUM_0,
        .rx_handle = rx_handle_,
        .tx_handle = tx_handle_,
    };
    data_if_ = audio_codec_new_i2s_data(&i2s_cfg);
    assert(data_if_ != NULL);

    // Output
    audio_codec_i2c_cfg_t i2c_cfg = {
        .port = (i2c_port_t)0,
        .addr = es8311_addr,
        .bus_handle = i2c_master_handle,
    };
    out_ctrl_if_ = audio_codec_new_i2c_ctrl(&i2c_cfg);
    assert(out_ctrl_if_ != NULL);

    gpio_if_ = audio_codec_new_gpio();
    assert(gpio_if_ != NULL);

    es8311_codec_cfg_t es8311_cfg = {};
    es8311_cfg.ctrl_if = out_ctrl_if_;
    es8311_cfg.gpio_if = gpio_if_;
    es8311_cfg.codec_mode = ESP_CODEC_DEV_WORK_MODE_DAC;
    es8311_cfg.pa_pin = pa_pin;
    es8311_cfg.use_mclk = true;
    es8311_cfg.hw_gain.pa_voltage = 5.0;
    es8311_cfg.hw_gain.codec_dac_voltage = 3.3;
    out_codec_if_ = es8311_codec_new(&es8311_cfg);
    assert(out_codec_if_ != NULL);

    esp_codec_dev_cfg_t dev_cfg = {
        .dev_type = ESP_CODEC_DEV_TYPE_OUT,
        .codec_if = out_codec_if_,
        .data_if = data_if_,
    };
    output_dev_ = esp_codec_dev_new(&dev_cfg);
    assert(output_dev_ != NULL);

    // Input
    i2c_cfg.addr = es7243e_addr << 1;
    in_ctrl_if_ = audio_codec_new_i2c_ctrl(&i2c_cfg);
    assert(in_ctrl_if_ != NULL);

    es7243e_codec_cfg_t es7243e_cfg = {};
    es7243e_cfg.ctrl_if = in_ctrl_if_;
    in_codec_if_ = es7243e_codec_new(&es7243e_cfg);
    assert(in_codec_if_ != NULL);

    dev_cfg.dev_type = ESP_CODEC_DEV_TYPE_IN;
    dev_cfg.codec_if = in_codec_if_;
    input_dev_ = esp_codec_dev_new(&dev_cfg);
    assert(input_dev_ != NULL);

    // Keep I2S channels always running. close() will only close the codec
    // device without disabling the I2S channel. This avoids full-duplex I2S
    // state issues when enabling/disabling input and output independently.
    esp_codec_set_disable_when_closed(output_dev_, false);
    esp_codec_set_disable_when_closed(input_dev_, false);

#if WATCHER_EXPERIMENTAL_SW_LOOPBACK_AEC
    ESP_LOGW(TAG,
             "SensecapAudioDevice initialized with EXPERIMENTAL SW TX loopback AEC "
             "(delay=%dms, gain=%d/%d, ring=%u samples)",
             WATCHER_SW_LOOPBACK_DELAY_MS, WATCHER_SW_LOOPBACK_GAIN_NUM,
             WATCHER_SW_LOOPBACK_GAIN_DEN, static_cast<unsigned>(kLoopbackRingCapacity));
#else
    ESP_LOGI(TAG, "SensecapAudioDevice initialized");
#endif
}

SensecapAudioCodec::~SensecapAudioCodec() {
    ESP_ERROR_CHECK(esp_codec_dev_close(output_dev_));
    esp_codec_dev_delete(output_dev_);
    ESP_ERROR_CHECK(esp_codec_dev_close(input_dev_));
    esp_codec_dev_delete(input_dev_);

    audio_codec_delete_codec_if(in_codec_if_);
    audio_codec_delete_ctrl_if(in_ctrl_if_);
    audio_codec_delete_codec_if(out_codec_if_);
    audio_codec_delete_ctrl_if(out_ctrl_if_);
    audio_codec_delete_gpio_if(gpio_if_);
    audio_codec_delete_data_if(data_if_);
}

void SensecapAudioCodec::CreateDuplexChannels(gpio_num_t mclk, gpio_num_t bclk, gpio_num_t ws, gpio_num_t dout, gpio_num_t din) {
    assert(input_sample_rate_ == output_sample_rate_);

    i2s_chan_config_t chan_cfg = {
        .id = I2S_NUM_0,
        .role = I2S_ROLE_MASTER,
        .dma_desc_num = AUDIO_CODEC_DMA_DESC_NUM,
        .dma_frame_num = AUDIO_CODEC_DMA_FRAME_NUM,
        .auto_clear_after_cb = true,
        .auto_clear_before_cb = false,
        .intr_priority = 0,
    };
    ESP_ERROR_CHECK(i2s_new_channel(&chan_cfg, &tx_handle_, &rx_handle_));

    i2s_std_config_t std_cfg = {
        .clk_cfg = {
            .sample_rate_hz = (uint32_t)output_sample_rate_,
            .clk_src = I2S_CLK_SRC_DEFAULT,
            .ext_clk_freq_hz = 0,
            .mclk_multiple = I2S_MCLK_MULTIPLE_256
        },
        .slot_cfg = {
            .data_bit_width = I2S_DATA_BIT_WIDTH_16BIT,
            .slot_bit_width = I2S_SLOT_BIT_WIDTH_AUTO,
            .slot_mode = I2S_SLOT_MODE_MONO,
            .slot_mask = I2S_STD_SLOT_BOTH,
            .ws_width = I2S_DATA_BIT_WIDTH_16BIT,
            .ws_pol = false,
            .bit_shift = true,
            .left_align = true,
            .big_endian = false,
            .bit_order_lsb = false
        },
        .gpio_cfg = {
            .mclk = mclk,
            .bclk = bclk,
            .ws = ws,
            .dout = dout,
            .din = din,
            .invert_flags = {
                .mclk_inv = false,
                .bclk_inv = false,
                .ws_inv = false
            }
        }
    };

    ESP_ERROR_CHECK(i2s_channel_init_std_mode(tx_handle_, &std_cfg));

    std_cfg.slot_cfg.slot_mask = I2S_STD_SLOT_RIGHT;
    ESP_ERROR_CHECK(i2s_channel_init_std_mode(rx_handle_, &std_cfg));
    ESP_ERROR_CHECK(i2s_channel_enable(tx_handle_));
    ESP_ERROR_CHECK(i2s_channel_enable(rx_handle_));
    ESP_LOGI(TAG, "Duplex channels created");
}

void SensecapAudioCodec::Start() {
    // A volume of 0 saved in NVS comes back at 70 here instead of the common default of 10
    bool saved_mute = Settings("audio", false).GetInt("output_volume", output_volume_) <= 0;
    AudioCodec::Start();
    if (saved_mute) {
        output_volume_ = 70;
        ESP_LOGW(TAG, "Saved output volume is muted, using %d on this board", output_volume_);
    }
}

void SensecapAudioCodec::SetOutputVolume(int volume) {
    ESP_ERROR_CHECK(esp_codec_dev_set_out_vol(output_dev_, volume));
    AudioCodec::SetOutputVolume(volume);
}

void SensecapAudioCodec::EnableInput(bool enable) {
#if WATCHER_EXPERIMENTAL_SW_LOOPBACK_AEC
    std::lock_guard<std::mutex> in_lock(input_mutex_);
    if (enable == input_enabled_) {
        return;
    }
    {
        std::lock_guard<std::mutex> ctrl_lock(data_if_mutex_);
        if (enable) {
            esp_codec_dev_sample_info_t fs = {
                .bits_per_sample = 16,
                .channel = 2,
                .channel_mask = ESP_CODEC_DEV_MAKE_CHANNEL_MASK(1),
                .sample_rate = (uint32_t)output_sample_rate_,
                .mclk_multiple = 0,
            };
            ESP_ERROR_CHECK(esp_codec_dev_open(input_dev_, &fs));
            ESP_ERROR_CHECK(esp_codec_dev_set_in_gain(input_dev_, 27.0));
        } else {
            ESP_ERROR_CHECK(esp_codec_dev_close(input_dev_));
        }
    }
    AudioCodec::EnableInput(enable);
    {
        std::lock_guard<std::mutex> lb_lock(loopback_mutex_);
        loopback_input_active_ = enable;
        ResetLoopbackBufferLocked();
    }
#else
    std::lock_guard<std::mutex> lock(data_if_mutex_);
    if (enable == input_enabled_) {
        return;
    }
    if (enable) {
        esp_codec_dev_sample_info_t fs = {
            .bits_per_sample = 16,
            .channel = 2,
            .channel_mask = ESP_CODEC_DEV_MAKE_CHANNEL_MASK(1),
            .sample_rate = (uint32_t)output_sample_rate_,
            .mclk_multiple = 0,
        };
        ESP_ERROR_CHECK(esp_codec_dev_open(input_dev_, &fs));
        ESP_ERROR_CHECK(esp_codec_dev_set_in_gain(input_dev_, 27.0));
    } else {
        ESP_ERROR_CHECK(esp_codec_dev_close(input_dev_));
    }
    AudioCodec::EnableInput(enable);
#endif
}

void SensecapAudioCodec::EnableOutput(bool enable) {
#if WATCHER_EXPERIMENTAL_SW_LOOPBACK_AEC
    std::lock_guard<std::mutex> out_lock(output_mutex_);
    if (enable == output_enabled_) {
        return;
    }
    if (!enable) {
        std::lock_guard<std::mutex> lb_lock(loopback_mutex_);
        loopback_output_active_ = false;
        ResetLoopbackBufferLocked();
    }
    {
        std::lock_guard<std::mutex> ctrl_lock(data_if_mutex_);
        if (enable) {
            // Play 16bit 1 channel
            esp_codec_dev_sample_info_t fs = {
                .bits_per_sample = 16,
                .channel = 1,
                .channel_mask = 0,
                .sample_rate = (uint32_t)output_sample_rate_,
                .mclk_multiple = 0,
            };
            ESP_ERROR_CHECK(esp_codec_dev_open(output_dev_, &fs));
            ESP_ERROR_CHECK(esp_codec_dev_set_out_vol(output_dev_, output_volume_));
            if (pa_pin_ != GPIO_NUM_NC) {
                gpio_set_level(pa_pin_, 1);
            }
        } else {
            ESP_ERROR_CHECK(esp_codec_dev_close(output_dev_));
            if (pa_pin_ != GPIO_NUM_NC) {
                gpio_set_level(pa_pin_, 0);
            }
            // TX is the I2S master and drives BCLK/WS for the ES7243E mic; closing the
            // output disables it, so re-enable to keep the clocks running for capture.
            esp_err_t ret = i2s_channel_enable(tx_handle_);
            if (ret != ESP_OK && ret != ESP_ERR_INVALID_STATE) {  // INVALID_STATE: still enabled
                ESP_LOGW(TAG, "Failed to keep TX clock running: %s", esp_err_to_name(ret));
            }
        }
    }
    AudioCodec::EnableOutput(enable);
    if (enable) {
        std::lock_guard<std::mutex> lb_lock(loopback_mutex_);
        loopback_output_active_ = true;
        ResetLoopbackBufferLocked();
    }
#else
    std::lock_guard<std::mutex> lock(data_if_mutex_);
    if (enable == output_enabled_) {
        return;
    }
    if (enable) {
        // Play 16bit 1 channel
        esp_codec_dev_sample_info_t fs = {
            .bits_per_sample = 16,
            .channel = 1,
            .channel_mask = 0,
            .sample_rate = (uint32_t)output_sample_rate_,
            .mclk_multiple = 0,
        };
        ESP_ERROR_CHECK(esp_codec_dev_open(output_dev_, &fs));
        ESP_ERROR_CHECK(esp_codec_dev_set_out_vol(output_dev_, output_volume_));
        if (pa_pin_ != GPIO_NUM_NC) {
            gpio_set_level(pa_pin_, 1);
        }
    } else {
        ESP_ERROR_CHECK(esp_codec_dev_close(output_dev_));
        if (pa_pin_ != GPIO_NUM_NC) {
            gpio_set_level(pa_pin_, 0);
        }
        // TX is the I2S master and drives BCLK/WS for the ES7243E mic; closing the
        // output disables it, so re-enable to keep the clocks running for capture.
        esp_err_t ret = i2s_channel_enable(tx_handle_);
        if (ret != ESP_OK && ret != ESP_ERR_INVALID_STATE) {  // INVALID_STATE: still enabled
            ESP_LOGW(TAG, "Failed to keep TX clock running: %s", esp_err_to_name(ret));
        }
    }
    AudioCodec::EnableOutput(enable);
#endif
}

#if WATCHER_EXPERIMENTAL_SW_LOOPBACK_AEC
void SensecapAudioCodec::ResetLoopbackBufferLocked() {
    loopback_read_idx_ = 0;
    loopback_write_idx_ = 0;
    loopback_count_ = 0;
    loopback_primed_ = false;
}

void SensecapAudioCodec::PushLoopbackSamples(const int16_t* data, int samples) {
    if (data == nullptr || samples <= 0) {
        return;
    }

    std::lock_guard<std::mutex> lock(loopback_mutex_);
    if (!loopback_output_active_ || !loopback_input_active_) {
        if (loopback_count_ > 0 || loopback_primed_) {
            ResetLoopbackBufferLocked();
        }
        return;
    }

    // Prime the configured delay offset with silence on the start of a new playback burst
    // so Read() aligns the TX reference with DMA + speaker-to-mic acoustic latency.
    if (!loopback_primed_) {
        ResetLoopbackBufferLocked();
        if (kLoopbackDelaySamples > 0) {
            std::memset(loopback_ring_.data(), 0, kLoopbackDelaySamples * sizeof(int16_t));
            loopback_write_idx_ = kLoopbackDelaySamples % kLoopbackRingCapacity;
            loopback_count_ = kLoopbackDelaySamples;
        }
        loopback_primed_ = true;
    }

    size_t count = static_cast<size_t>(samples);
    if (count >= kLoopbackRingCapacity) {
        data += (count - kLoopbackRingCapacity);
        count = kLoopbackRingCapacity;
        ResetLoopbackBufferLocked();
        loopback_primed_ = true;
    } else if (loopback_count_ + count > kLoopbackRingCapacity) {
        size_t overflow = loopback_count_ + count - kLoopbackRingCapacity;
        loopback_read_idx_ = (loopback_read_idx_ + overflow) % kLoopbackRingCapacity;
        loopback_count_ -= overflow;
    }

    for (size_t i = 0; i < count; ++i) {
        loopback_ring_[loopback_write_idx_] = ScaleLoopbackSample(data[i]);
        ++loopback_write_idx_;
        if (loopback_write_idx_ == kLoopbackRingCapacity) {
            loopback_write_idx_ = 0;
        }
    }
    loopback_count_ += count;
}

void SensecapAudioCodec::PopLoopbackAndInterleave(int16_t* dest, const int16_t* mic, size_t frames) {
    std::lock_guard<std::mutex> lock(loopback_mutex_);
    if (!loopback_output_active_) {
        if (loopback_count_ > 0 || loopback_primed_) {
            ResetLoopbackBufferLocked();
        }
        for (size_t i = 0; i < frames; ++i) {
            dest[2 * i] = mic[i];
            dest[2 * i + 1] = 0;
        }
        return;
    }

    for (size_t i = 0; i < frames; ++i) {
        dest[2 * i] = mic[i];
        if (loopback_count_ > 0) {
            dest[2 * i + 1] = loopback_ring_[loopback_read_idx_];
            ++loopback_read_idx_;
            if (loopback_read_idx_ == kLoopbackRingCapacity) {
                loopback_read_idx_ = 0;
            }
            --loopback_count_;
        } else {
            dest[2 * i + 1] = 0;
        }
    }

    if (loopback_count_ == 0) {
        loopback_primed_ = false;
    }
}
#endif

int SensecapAudioCodec::Read(int16_t* dest, int samples) {
#if WATCHER_EXPERIMENTAL_SW_LOOPBACK_AEC
    if (dest == nullptr || samples <= 0) {
        return 0;
    }
    std::lock_guard<std::mutex> in_lock(input_mutex_);
    if (!input_enabled_) {
        std::memset(dest, 0, static_cast<size_t>(samples) * sizeof(int16_t));
        {
            std::lock_guard<std::mutex> lb_lock(loopback_mutex_);
            if (!loopback_output_active_ && (loopback_count_ > 0 || loopback_primed_)) {
                ResetLoopbackBufferLocked();
            }
        }
        return samples;
    }

    const size_t total_frames = static_cast<size_t>(samples) / 2;
    size_t offset = 0;
    while (offset < total_frames) {
        const size_t chunk_frames = std::min(total_frames - offset, kMicScratchFrames);
        esp_err_t ret =
            esp_codec_dev_read(input_dev_, mic_scratch_.data(), chunk_frames * sizeof(int16_t));
        if (ret != ESP_CODEC_DEV_OK) {
            std::memset(dest, 0, static_cast<size_t>(samples) * sizeof(int16_t));
            return 0;
        }
        PopLoopbackAndInterleave(dest + offset * 2, mic_scratch_.data(), chunk_frames);
        offset += chunk_frames;
    }
    if ((samples & 1) != 0) {
        dest[samples - 1] = 0;
    }
    return samples;
#else
    std::lock_guard<std::mutex> lock(data_if_mutex_);
    if (input_enabled_) {
        esp_err_t ret = esp_codec_dev_read(input_dev_, (void*)dest, samples * sizeof(int16_t));
        if (ret != ESP_CODEC_DEV_OK) {
            std::memset(dest, 0, samples * sizeof(int16_t));
            return 0;
        }
    } else {
        std::memset(dest, 0, samples * sizeof(int16_t));
    }
    return samples;
#endif
}

int SensecapAudioCodec::Write(const int16_t* data, int samples) {
#if WATCHER_EXPERIMENTAL_SW_LOOPBACK_AEC
    {
        std::lock_guard<std::mutex> out_lock(output_mutex_);
        if (output_enabled_) {
            PushLoopbackSamples(data, samples);
            ESP_ERROR_CHECK_WITHOUT_ABORT(
                esp_codec_dev_write(output_dev_, (void*)data, samples * sizeof(int16_t)));
        } else {
            std::lock_guard<std::mutex> lb_lock(loopback_mutex_);
            if (loopback_count_ > 0 || loopback_primed_) {
                ResetLoopbackBufferLocked();
            }
        }
    }
    RemoteDisplay::GetInstance()->ForwardPcmAudio(data, samples, output_sample_rate_);
    return samples;
#else
    {
        std::lock_guard<std::mutex> lock(data_if_mutex_);
        if (output_enabled_) {
            ESP_ERROR_CHECK_WITHOUT_ABORT(esp_codec_dev_write(output_dev_, (void*)data, samples * sizeof(int16_t)));
        }
    }
    RemoteDisplay::GetInstance()->ForwardPcmAudio(data, samples, output_sample_rate_);
    return samples;
#endif
}
