"""Host-side C++ unit tests for SenseCAP Watcher software TX loopback AEC."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
WATCHER_DIR = ROOT / "main/boards/sensecap-watcher"


STUB_HEADERS = {
    "esp_err.h": r"""
#pragma once
#include <cassert>
using esp_err_t = int;
constexpr esp_err_t ESP_OK = 0;
constexpr esp_err_t ESP_FAIL = -1;
constexpr esp_err_t ESP_ERR_INVALID_STATE = 0x103;
inline const char* esp_err_to_name(esp_err_t) { return "ERR"; }
#define ESP_ERROR_CHECK(x) do { esp_err_t _rc = (x); assert(_rc == ESP_OK); } while (0)
#define ESP_ERROR_CHECK_WITHOUT_ABORT(x) do { (void)(x); } while (0)
""",
    "esp_log.h": r"""
#pragma once
#include "esp_err.h"
#define ESP_LOGI(...) ((void)0)
#define ESP_LOGW(...) ((void)0)
#define ESP_LOGE(...) ((void)0)
#define ESP_LOGD(...) ((void)0)
""",
    "driver/gpio.h": r"""
#pragma once
using gpio_num_t = int;
constexpr gpio_num_t GPIO_NUM_NC = -1;
constexpr gpio_num_t GPIO_NUM_0 = 0;
constexpr gpio_num_t GPIO_NUM_1 = 1;
constexpr gpio_num_t GPIO_NUM_2 = 2;
constexpr gpio_num_t GPIO_NUM_4 = 4;
constexpr gpio_num_t GPIO_NUM_5 = 5;
constexpr gpio_num_t GPIO_NUM_6 = 6;
constexpr gpio_num_t GPIO_NUM_7 = 7;
constexpr gpio_num_t GPIO_NUM_8 = 8;
constexpr gpio_num_t GPIO_NUM_9 = 9;
constexpr gpio_num_t GPIO_NUM_10 = 10;
constexpr gpio_num_t GPIO_NUM_11 = 11;
constexpr gpio_num_t GPIO_NUM_12 = 12;
constexpr gpio_num_t GPIO_NUM_13 = 13;
constexpr gpio_num_t GPIO_NUM_14 = 14;
constexpr gpio_num_t GPIO_NUM_15 = 15;
constexpr gpio_num_t GPIO_NUM_16 = 16;
constexpr gpio_num_t GPIO_NUM_17 = 17;
constexpr gpio_num_t GPIO_NUM_18 = 18;
constexpr gpio_num_t GPIO_NUM_21 = 21;
constexpr gpio_num_t GPIO_NUM_38 = 38;
constexpr gpio_num_t GPIO_NUM_39 = 39;
constexpr gpio_num_t GPIO_NUM_40 = 40;
constexpr gpio_num_t GPIO_NUM_41 = 41;
constexpr gpio_num_t GPIO_NUM_42 = 42;
constexpr gpio_num_t GPIO_NUM_45 = 45;
constexpr gpio_num_t GPIO_NUM_46 = 46;
constexpr gpio_num_t GPIO_NUM_47 = 47;
constexpr gpio_num_t GPIO_NUM_48 = 48;
inline int gpio_set_level(gpio_num_t, int) { return 0; }
""",
    "driver/spi_common.h": r"""
#pragma once
constexpr int SPI2_HOST = 1;
constexpr int SPI3_HOST = 2;
""",
    "esp_io_expander.h": r"""
#pragma once
#include <cstdint>
constexpr uint16_t IO_EXPANDER_PIN_NUM_0 = 1u << 0;
constexpr uint16_t IO_EXPANDER_PIN_NUM_1 = 1u << 1;
constexpr uint16_t IO_EXPANDER_PIN_NUM_2 = 1u << 2;
constexpr uint16_t IO_EXPANDER_PIN_NUM_3 = 1u << 3;
constexpr uint16_t IO_EXPANDER_PIN_NUM_4 = 1u << 4;
constexpr uint16_t IO_EXPANDER_PIN_NUM_5 = 1u << 5;
constexpr uint16_t IO_EXPANDER_PIN_NUM_6 = 1u << 6;
constexpr uint16_t IO_EXPANDER_PIN_NUM_7 = 1u << 7;
constexpr uint16_t IO_EXPANDER_PIN_NUM_8 = 1u << 8;
constexpr uint16_t IO_EXPANDER_PIN_NUM_9 = 1u << 9;
constexpr uint16_t IO_EXPANDER_PIN_NUM_10 = 1u << 10;
constexpr uint16_t IO_EXPANDER_PIN_NUM_11 = 1u << 11;
constexpr uint16_t IO_EXPANDER_PIN_NUM_12 = 1u << 12;
constexpr uint16_t IO_EXPANDER_PIN_NUM_13 = 1u << 13;
constexpr uint16_t IO_EXPANDER_PIN_NUM_14 = 1u << 14;
constexpr uint16_t IO_EXPANDER_PIN_NUM_15 = 1u << 15;
""",
    "driver/i2c_master.h": r"""
#pragma once
using i2c_port_t = int;
constexpr int I2C_NUM_0 = 0;
""",
    "driver/i2s_tdm.h": r"""
#pragma once
#include <cstdint>
#include "driver/gpio.h"
#include "esp_err.h"

struct i2s_chan_obj_t { int id; };
using i2s_chan_handle_t = i2s_chan_obj_t*;

constexpr int I2S_NUM_0 = 0;
constexpr int I2S_ROLE_MASTER = 0;
constexpr int I2S_CLK_SRC_DEFAULT = 0;
constexpr int I2S_MCLK_MULTIPLE_256 = 256;
constexpr int I2S_DATA_BIT_WIDTH_16BIT = 16;
constexpr int I2S_SLOT_BIT_WIDTH_AUTO = 0;
constexpr int I2S_SLOT_MODE_MONO = 1;
constexpr int I2S_STD_SLOT_BOTH = 3;
constexpr int I2S_STD_SLOT_RIGHT = 2;

struct i2s_chan_config_t {
    int id;
    int role;
    int dma_desc_num;
    int dma_frame_num;
    bool auto_clear_after_cb;
    bool auto_clear_before_cb;
    int intr_priority;
};

struct i2s_std_clk_config_t {
    uint32_t sample_rate_hz;
    int clk_src;
    uint32_t ext_clk_freq_hz;
    int mclk_multiple;
};

struct i2s_std_slot_config_t {
    int data_bit_width;
    int slot_bit_width;
    int slot_mode;
    int slot_mask;
    int ws_width;
    bool ws_pol;
    bool bit_shift;
    bool left_align;
    bool big_endian;
    bool bit_order_lsb;
};

struct i2s_std_gpio_invert_t {
    bool mclk_inv;
    bool bclk_inv;
    bool ws_inv;
};

struct i2s_std_gpio_config_t {
    gpio_num_t mclk;
    gpio_num_t bclk;
    gpio_num_t ws;
    gpio_num_t dout;
    gpio_num_t din;
    i2s_std_gpio_invert_t invert_flags;
};

struct i2s_std_config_t {
    i2s_std_clk_config_t clk_cfg;
    i2s_std_slot_config_t slot_cfg;
    i2s_std_gpio_config_t gpio_cfg;
};

inline esp_err_t i2s_new_channel(const i2s_chan_config_t*, i2s_chan_handle_t* tx, i2s_chan_handle_t* rx) {
    static i2s_chan_obj_t tx_obj{1};
    static i2s_chan_obj_t rx_obj{2};
    if (tx) *tx = &tx_obj;
    if (rx) *rx = &rx_obj;
    return ESP_OK;
}
inline esp_err_t i2s_channel_init_std_mode(i2s_chan_handle_t, const i2s_std_config_t*) { return ESP_OK; }
inline esp_err_t i2s_channel_enable(i2s_chan_handle_t) { return ESP_OK; }
""",
    "audio_codec.h": r"""
#pragma once
#include <vector>
#include <cstdint>
#include "driver/i2s_tdm.h"

#define AUDIO_CODEC_DMA_DESC_NUM 6
#define AUDIO_CODEC_DMA_FRAME_NUM 240

class AudioCodec {
public:
    AudioCodec() = default;
    virtual ~AudioCodec() = default;

    virtual void SetOutputVolume(int volume) { output_volume_ = volume; }
    virtual void SetInputGain(float gain) { input_gain_ = gain; }
    virtual void EnableInput(bool enable) { input_enabled_ = enable; }
    virtual void EnableOutput(bool enable) { output_enabled_ = enable; }

    virtual void OutputData(std::vector<int16_t>& data) {
        Write(data.data(), static_cast<int>(data.size()));
    }
    virtual bool InputData(std::vector<int16_t>& data) {
        return Read(data.data(), static_cast<int>(data.size())) > 0;
    }
    virtual void Start() {}

    inline bool duplex() const { return duplex_; }
    inline bool input_reference() const { return input_reference_; }
    inline int input_sample_rate() const { return input_sample_rate_; }
    inline int output_sample_rate() const { return output_sample_rate_; }
    inline int input_channels() const { return input_channels_; }
    inline int output_channels() const { return output_channels_; }
    inline int output_volume() const { return output_volume_; }
    inline float input_gain() const { return input_gain_; }
    inline bool input_enabled() const { return input_enabled_; }
    inline bool output_enabled() const { return output_enabled_; }

protected:
    i2s_chan_handle_t tx_handle_ = nullptr;
    i2s_chan_handle_t rx_handle_ = nullptr;

    bool duplex_ = false;
    bool input_reference_ = false;
    bool input_enabled_ = false;
    bool output_enabled_ = false;
    int input_sample_rate_ = 0;
    int output_sample_rate_ = 0;
    int input_channels_ = 1;
    int output_channels_ = 1;
    int output_volume_ = 70;
    float input_gain_ = 0.0f;

    virtual int Read(int16_t* dest, int samples) = 0;
    virtual int Write(const int16_t* data, int samples) = 0;
};
""",
    "esp_codec_dev_defaults.h": r"""
#pragma once
#include <cstdint>
#include "driver/gpio.h"
#include "driver/i2c_master.h"
#include "driver/i2s_tdm.h"

#define ES8311_CODEC_DEFAULT_ADDR 0x30
#define ESP_CODEC_DEV_WORK_MODE_DAC 1

struct audio_codec_data_if_t { int dummy; };
struct audio_codec_ctrl_if_t { int dummy; };
struct audio_codec_if_t { int dummy; };
struct audio_codec_gpio_if_t { int dummy; };

struct audio_codec_i2s_cfg_t {
    int port;
    i2s_chan_handle_t rx_handle;
    i2s_chan_handle_t tx_handle;
};

struct audio_codec_i2c_cfg_t {
    i2c_port_t port;
    uint8_t addr;
    void* bus_handle;
};

struct es8311_hw_gain_t {
    float pa_voltage;
    float codec_dac_voltage;
};

struct es8311_codec_cfg_t {
    const audio_codec_ctrl_if_t* ctrl_if;
    const audio_codec_gpio_if_t* gpio_if;
    int codec_mode;
    gpio_num_t pa_pin;
    bool use_mclk;
    es8311_hw_gain_t hw_gain;
};

struct es7243e_codec_cfg_t {
    const audio_codec_ctrl_if_t* ctrl_if;
};

inline const audio_codec_data_if_t* audio_codec_new_i2s_data(const audio_codec_i2s_cfg_t*) {
    return new audio_codec_data_if_t{1};
}
inline const audio_codec_ctrl_if_t* audio_codec_new_i2c_ctrl(const audio_codec_i2c_cfg_t*) {
    return new audio_codec_ctrl_if_t{1};
}
inline const audio_codec_gpio_if_t* audio_codec_new_gpio() {
    return new audio_codec_gpio_if_t{1};
}
inline const audio_codec_if_t* es8311_codec_new(const es8311_codec_cfg_t*) {
    return new audio_codec_if_t{1};
}
inline const audio_codec_if_t* es7243e_codec_new(const es7243e_codec_cfg_t*) {
    return new audio_codec_if_t{1};
}
inline void audio_codec_delete_codec_if(const audio_codec_if_t* p) { delete p; }
inline void audio_codec_delete_ctrl_if(const audio_codec_ctrl_if_t* p) { delete p; }
inline void audio_codec_delete_gpio_if(const audio_codec_gpio_if_t* p) { delete p; }
inline void audio_codec_delete_data_if(const audio_codec_data_if_t* p) { delete p; }
""",
    "esp_codec_dev.h": r"""
#pragma once
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <deque>
#include <vector>
#include "esp_err.h"
#include "esp_codec_dev_defaults.h"

#define ESP_CODEC_DEV_OK 0
#define ESP_CODEC_DEV_TYPE_IN 1
#define ESP_CODEC_DEV_TYPE_OUT 2
#define ESP_CODEC_DEV_MAKE_CHANNEL_MASK(ch) (1u << (ch))

struct esp_codec_dev_cfg_t {
    int dev_type;
    const audio_codec_if_t* codec_if;
    const audio_codec_data_if_t* data_if;
};

struct esp_codec_dev_sample_info_t {
    int bits_per_sample;
    int channel;
    uint32_t channel_mask;
    uint32_t sample_rate;
    int mclk_multiple;
};

struct esp_codec_dev_obj_t {
    int dev_type;
    bool open = false;
};
using esp_codec_dev_handle_t = esp_codec_dev_obj_t*;

struct MockCodecIo {
    std::deque<int16_t> rx_samples;
    std::vector<int16_t> tx_written;
    std::vector<int> read_byte_sizes;
    bool fail_next_read = false;

    static MockCodecIo& Instance() {
        static MockCodecIo io;
        return io;
    }

    void Reset() {
        rx_samples.clear();
        tx_written.clear();
        read_byte_sizes.clear();
        fail_next_read = false;
    }

    void PushMic(const std::vector<int16_t>& samples) {
        for (int16_t s : samples) {
            rx_samples.push_back(s);
        }
    }
};

inline esp_codec_dev_handle_t esp_codec_dev_new(const esp_codec_dev_cfg_t* cfg) {
    return new esp_codec_dev_obj_t{cfg->dev_type, false};
}
inline void esp_codec_dev_delete(esp_codec_dev_handle_t dev) { delete dev; }
inline esp_err_t esp_codec_dev_open(esp_codec_dev_handle_t dev, const esp_codec_dev_sample_info_t*) {
    dev->open = true;
    return ESP_OK;
}
inline esp_err_t esp_codec_dev_close(esp_codec_dev_handle_t dev) {
    dev->open = false;
    return ESP_OK;
}
inline esp_err_t esp_codec_dev_set_out_vol(esp_codec_dev_handle_t, int) { return ESP_OK; }
inline esp_err_t esp_codec_dev_set_in_gain(esp_codec_dev_handle_t, float) { return ESP_OK; }
inline void esp_codec_set_disable_when_closed(esp_codec_dev_handle_t, bool) {}

inline esp_err_t esp_codec_dev_read(esp_codec_dev_handle_t dev, void* data, int len) {
    auto& io = MockCodecIo::Instance();
    assert(dev && dev->dev_type == ESP_CODEC_DEV_TYPE_IN && dev->open);
    io.read_byte_sizes.push_back(len);
    if (io.fail_next_read) {
        io.fail_next_read = false;
        return ESP_FAIL;
    }
    assert(len % static_cast<int>(sizeof(int16_t)) == 0);
    int count = len / static_cast<int>(sizeof(int16_t));
    auto* out = static_cast<int16_t*>(data);
    for (int i = 0; i < count; ++i) {
        if (!io.rx_samples.empty()) {
            out[i] = io.rx_samples.front();
            io.rx_samples.pop_front();
        } else {
            out[i] = 0;
        }
    }
    return ESP_CODEC_DEV_OK;
}

inline esp_err_t esp_codec_dev_write(esp_codec_dev_handle_t dev, void* data, int len) {
    auto& io = MockCodecIo::Instance();
    assert(dev && dev->dev_type == ESP_CODEC_DEV_TYPE_OUT && dev->open);
    assert(len % static_cast<int>(sizeof(int16_t)) == 0);
    int count = len / static_cast<int>(sizeof(int16_t));
    const auto* in = static_cast<const int16_t*>(data);
    io.tx_written.insert(io.tx_written.end(), in, in + count);
    return ESP_OK;
}
""",
    "remote_display.h": r"""
#pragma once
#include <cstdint>
#include <vector>

class RemoteDisplay {
public:
    std::vector<int16_t> forwarded;
    static RemoteDisplay* GetInstance() {
        static RemoteDisplay instance;
        return &instance;
    }
    void ForwardPcmAudio(const int16_t* data, int samples, int) {
        if (data && samples > 0) {
            forwarded.insert(forwarded.end(), data, data + samples);
        }
    }
};
""",
    "settings.h": r"""
#pragma once
class Settings {
public:
    Settings(const char*, bool) {}
    int GetInt(const char*, int fallback) const { return fallback; }
};
""",
}


TEST_DRIVER_CC = r"""
#include "sensecap_audio_codec.h"

#include <cassert>
#include <cstdint>
#include <string>
#include <vector>

static SensecapAudioCodec MakeCodec() {
    return SensecapAudioCodec(
        nullptr,
        AUDIO_INPUT_SAMPLE_RATE,
        AUDIO_OUTPUT_SAMPLE_RATE,
        AUDIO_I2S_GPIO_MCLK,
        AUDIO_I2S_GPIO_BCLK,
        AUDIO_I2S_GPIO_WS,
        AUDIO_I2S_GPIO_DOUT,
        AUDIO_I2S_GPIO_DIN,
        AUDIO_CODEC_PA_PIN,
        AUDIO_CODEC_ES8311_ADDR,
        AUDIO_CODEC_ES7243E_ADDR,
        AUDIO_INPUT_REFERENCE);
}

static std::vector<int16_t> MakeMicPattern(size_t frames, int seed) {
    std::vector<int16_t> mic(frames);
    for (size_t i = 0; i < frames; ++i) {
        // Non-zero distinctive pattern that differs from TX ramps/impulses.
        int v = ((static_cast<int>(i) * 13 + seed * 97) % 10000) - 5000;
        if (v == 0) v = 7;
        mic[i] = static_cast<int16_t>(v);
    }
    return mic;
}

#if WATCHER_EXPERIMENTAL_SW_LOOPBACK_AEC
static constexpr size_t kExpectedDelaySamples =
    (static_cast<size_t>(WATCHER_SW_LOOPBACK_DELAY_MS) * AUDIO_OUTPUT_SAMPLE_RATE) / 1000;
static constexpr size_t kExpectedRingCapacity = kExpectedDelaySamples + 4096;

static int16_t ExpectedScaled(int16_t s) {
    int32_t scaled = (static_cast<int32_t>(s) * WATCHER_SW_LOOPBACK_GAIN_NUM) /
                     WATCHER_SW_LOOPBACK_GAIN_DEN;
    if (scaled > 32767) return 32767;
    if (scaled < -32768) return -32768;
    return static_cast<int16_t>(scaled);
}

static void TestImpulseAndRampAlignment() {
    MockCodecIo::Instance().Reset();
    auto codec = MakeCodec();
    assert(AUDIO_INPUT_REFERENCE == true);
    assert(codec.input_reference() == true);
    assert(codec.input_channels() == 2);

    codec.EnableInput(true);
    codec.EnableOutput(true);

    // Build a 1440-sample (60ms) TX frame with impulse + linear ramp + extreme values.
    constexpr size_t kTxLen = 1440;
    std::vector<int16_t> tx(kTxLen, 0);
    tx[0] = 12345;
    tx[1] = -23456;
    tx[2] = 30000;
    tx[3] = -30000;
    for (size_t i = 4; i < kTxLen; ++i) {
        tx[i] = static_cast<int16_t>((static_cast<int>(i) - 700) * 20);
    }
    codec.OutputData(tx);

    // Read across multiple chunks including a large multi-chunk read (> kMicScratchFrames=480)
    // to verify delay alignment, lossless Mic channel, and chunked scratch reads.
    const size_t total_frames = kExpectedDelaySamples + kTxLen + 240;
    const auto mic = MakeMicPattern(total_frames, 1);
    MockCodecIo::Instance().PushMic(mic);

    std::vector<int16_t> interleaved;
    size_t read_frames = 0;
    const size_t chunk_plan[] = {240, 240, 720, 600, 360};
    for (size_t c : chunk_plan) {
        if (read_frames >= total_frames) break;
        size_t frames = std::min(c, total_frames - read_frames);
        std::vector<int16_t> buf(frames * 2, 0x5555);
        assert(codec.InputData(buf));
        interleaved.insert(interleaved.end(), buf.begin(), buf.end());
        read_frames += frames;
    }
    while (read_frames < total_frames) {
        size_t frames = std::min<size_t>(240, total_frames - read_frames);
        std::vector<int16_t> buf(frames * 2, 0x5555);
        assert(codec.InputData(buf));
        interleaved.insert(interleaved.end(), buf.begin(), buf.end());
        read_frames += frames;
    }

    assert(interleaved.size() == total_frames * 2);
    for (size_t i = 0; i < total_frames; ++i) {
        // Channel 0: Mic must be lossless.
        assert(interleaved[2 * i] == mic[i]);
        // Channel 1: TxRef must have exact delay zeros, then scaled TX, then zeros.
        int16_t expected_ref = 0;
        if (i >= kExpectedDelaySamples && i < kExpectedDelaySamples + kTxLen) {
            expected_ref = ExpectedScaled(tx[i - kExpectedDelaySamples]);
        }
        assert(interleaved[2 * i + 1] == expected_ref);
    }

    // After draining to silence while output stays enabled (duplex mode),
    // the next TX burst must cleanly re-prime the configured delay offset.
    std::vector<int16_t> burst2(300);
    for (size_t i = 0; i < burst2.size(); ++i) {
        burst2[i] = static_cast<int16_t>(1000 + i * 3);
    }
    codec.OutputData(burst2);
    const size_t burst2_frames = kExpectedDelaySamples + burst2.size();
    const auto mic2 = MakeMicPattern(burst2_frames, 2);
    MockCodecIo::Instance().PushMic(mic2);
    std::vector<int16_t> out2(burst2_frames * 2, 0);
    assert(codec.InputData(out2));
    for (size_t i = 0; i < burst2_frames; ++i) {
        assert(out2[2 * i] == mic2[i]);
        int16_t expected_ref =
            (i < kExpectedDelaySamples) ? 0 : ExpectedScaled(burst2[i - kExpectedDelaySamples]);
        assert(out2[2 * i + 1] == expected_ref);
    }
}

static void TestRingWrapAroundAndOverflow() {
    MockCodecIo::Instance().Reset();
    auto codec = MakeCodec();
    codec.EnableInput(true);
    codec.EnableOutput(true);

    // Part A: Steady-state wrap-around across > 3x ring capacity with uneven write/read sizes.
    std::deque<int16_t> expected_ref_fifo;
    for (size_t i = 0; i < kExpectedDelaySamples; ++i) {
        expected_ref_fifo.push_back(0);
    }

    int seq = 1;
    const size_t rounds = (kExpectedRingCapacity * 3) / 600 + 2;
    for (size_t r = 0; r < rounds; ++r) {
        std::vector<int16_t> tx(600);
        for (size_t i = 0; i < tx.size(); ++i) {
            tx[i] = static_cast<int16_t>((seq * 17) % 20000 - 10000);
            expected_ref_fifo.push_back(ExpectedScaled(tx[i]));
            ++seq;
        }
        codec.OutputData(tx);

        // Drain 600 frames in uneven chunks (240 + 360) so indices wrap past capacity smoothly.
        for (size_t chunk : {240u, 360u}) {
            auto mic = MakeMicPattern(chunk, static_cast<int>(r * 10 + chunk));
            MockCodecIo::Instance().PushMic(mic);
            std::vector<int16_t> out(chunk * 2, 0);
            assert(codec.InputData(out));
            for (size_t i = 0; i < chunk; ++i) {
                assert(out[2 * i] == mic[i]);
                assert(!expected_ref_fifo.empty());
                assert(out[2 * i + 1] == expected_ref_fifo.front());
                expected_ref_fifo.pop_front();
            }
        }
    }

    // Drain remaining delay tail to empty.
    {
        auto mic = MakeMicPattern(expected_ref_fifo.size(), 99);
        MockCodecIo::Instance().PushMic(mic);
        std::vector<int16_t> out(expected_ref_fifo.size() * 2, 0);
        assert(codec.InputData(out));
        for (size_t i = 0; i < mic.size(); ++i) {
            assert(out[2 * i] == mic[i]);
            assert(out[2 * i + 1] == expected_ref_fifo.front());
            expected_ref_fifo.pop_front();
        }
    }

    // Part B: Incremental overflow (multiple writes without reading) must drop oldest
    // and retain the newest kExpectedRingCapacity samples without corruption or OOB.
    const size_t total_over = kExpectedRingCapacity + 1500;
    std::vector<int16_t> all_over(total_over);
    for (size_t i = 0; i < total_over; ++i) {
        all_over[i] = static_cast<int16_t>((i * 7 + 13) % 15000 - 7500);
    }
    for (size_t pos = 0; pos < total_over; pos += 1000) {
        size_t n = std::min<size_t>(1000, total_over - pos);
        std::vector<int16_t> chunk(all_over.begin() + pos, all_over.begin() + pos + n);
        codec.OutputData(chunk);
    }
    {
        const size_t check_frames = kExpectedRingCapacity + 64;
        auto mic = MakeMicPattern(check_frames, 77);
        MockCodecIo::Instance().PushMic(mic);
        std::vector<int16_t> out(check_frames * 2, 0);
        assert(codec.InputData(out));
        const size_t tail_start = total_over - kExpectedRingCapacity;
        for (size_t i = 0; i < check_frames; ++i) {
            assert(out[2 * i] == mic[i]);
            int16_t expected_ref =
                (i < kExpectedRingCapacity) ? ExpectedScaled(all_over[tail_start + i]) : 0;
            assert(out[2 * i + 1] == expected_ref);
        }
    }

    // Part C: Single oversized write (> kExpectedRingCapacity) must keep the newest tail safely.
    const size_t huge_len = kExpectedRingCapacity + 777;
    std::vector<int16_t> huge(huge_len);
    for (size_t i = 0; i < huge_len; ++i) {
        huge[i] = static_cast<int16_t>((i * 11 + 5) % 16000 - 8000);
    }
    codec.OutputData(huge);
    {
        auto mic = MakeMicPattern(kExpectedRingCapacity, 88);
        MockCodecIo::Instance().PushMic(mic);
        std::vector<int16_t> out(kExpectedRingCapacity * 2, 0);
        assert(codec.InputData(out));
        const size_t tail_start = huge_len - kExpectedRingCapacity;
        for (size_t i = 0; i < kExpectedRingCapacity; ++i) {
            assert(out[2 * i] == mic[i]);
            assert(out[2 * i + 1] == ExpectedScaled(huge[tail_start + i]));
        }
    }
}

static void TestOutputDisabledZerosAndClearsResidual() {
    MockCodecIo::Instance().Reset();
    auto codec = MakeCodec();
    codec.EnableInput(true);
    codec.EnableOutput(true);

    // Push non-zero TX audio, read only part of it so residual remains buffered.
    std::vector<int16_t> tx(1200, 4321);
    codec.OutputData(tx);
    {
        auto mic = MakeMicPattern(kExpectedDelaySamples + 100, 3);
        MockCodecIo::Instance().PushMic(mic);
        std::vector<int16_t> out(mic.size() * 2, 0);
        assert(codec.InputData(out));
        assert(out[2 * kExpectedDelaySamples + 1] == ExpectedScaled(4321));
    }

    // Disable output: reference channel must immediately become pure 0 and drop all residuals.
    codec.EnableOutput(false);
    assert(!codec.output_enabled());

    // Even if Write() is invoked while !output_enabled_, nothing may enter the reference channel.
    std::vector<int16_t> muted_tx(480, 9999);
    codec.OutputData(muted_tx);

    {
        auto mic = MakeMicPattern(600, 4);
        MockCodecIo::Instance().PushMic(mic);
        std::vector<int16_t> out(mic.size() * 2, 0x1234);
        assert(codec.InputData(out));
        for (size_t i = 0; i < mic.size(); ++i) {
            assert(out[2 * i] == mic[i]);
            assert(out[2 * i + 1] == 0);
        }
    }

    // Re-enable output: no stale 4321/9999 samples may reappear; a new TX write starts
    // cleanly with kExpectedDelaySamples zeros followed by the new signal.
    codec.EnableOutput(true);
    {
        auto mic = MakeMicPattern(240, 5);
        MockCodecIo::Instance().PushMic(mic);
        std::vector<int16_t> out(mic.size() * 2, 0x1234);
        assert(codec.InputData(out));
        for (size_t i = 0; i < mic.size(); ++i) {
            assert(out[2 * i] == mic[i]);
            assert(out[2 * i + 1] == 0);
        }
    }

    std::vector<int16_t> fresh_tx(300, -2222);
    codec.OutputData(fresh_tx);
    {
        const size_t total = kExpectedDelaySamples + fresh_tx.size();
        auto mic = MakeMicPattern(total, 6);
        MockCodecIo::Instance().PushMic(mic);
        std::vector<int16_t> out(total * 2, 0);
        assert(codec.InputData(out));
        for (size_t i = 0; i < total; ++i) {
            assert(out[2 * i] == mic[i]);
            int16_t expected_ref = (i < kExpectedDelaySamples) ? 0 : ExpectedScaled(-2222);
            assert(out[2 * i + 1] == expected_ref);
        }
    }
}
#else
static void TestDefaultModeMonoPassthrough() {
    MockCodecIo::Instance().Reset();
    auto codec = MakeCodec();
    assert(WATCHER_EXPERIMENTAL_SW_LOOPBACK_AEC == 0);
    assert(AUDIO_INPUT_REFERENCE == false);
    assert(codec.input_reference() == false);
    assert(codec.input_channels() == 1);

    codec.EnableInput(true);
    codec.EnableOutput(true);

    std::vector<int16_t> tx(480, 7777);
    codec.OutputData(tx);

    const auto mic = MakeMicPattern(240, 11);
    MockCodecIo::Instance().PushMic(mic);
    std::vector<int16_t> out(mic.size(), 0);
    assert(codec.InputData(out));
    assert(out == mic);
    // Mono Read() must issue a single read of exact mic byte count.
    assert(MockCodecIo::Instance().read_byte_sizes.size() == 1);
    assert(MockCodecIo::Instance().read_byte_sizes[0] ==
           static_cast<int>(mic.size() * sizeof(int16_t)));
}
#endif

int main(int argc, char** argv) {
    assert(argc == 2);
    std::string test = argv[1];
#if WATCHER_EXPERIMENTAL_SW_LOOPBACK_AEC
    if (test == "impulse_ramp_alignment") {
        TestImpulseAndRampAlignment();
        return 0;
    }
    if (test == "wrap_around_and_overflow") {
        TestRingWrapAroundAndOverflow();
        return 0;
    }
    if (test == "output_disabled_clears_residual") {
        TestOutputDisabledZerosAndClearsResidual();
        return 0;
    }
#else
    if (test == "default_mono_passthrough") {
        TestDefaultModeMonoPassthrough();
        return 0;
    }
#endif
    assert(false && "Unknown test case");
    return 1;
}
"""


def find_compiler():
    return shutil.which("g++") or shutil.which("c++")


@unittest.skipUnless(find_compiler(), "requires a host C++ compiler (g++ or c++)")
class WatcherSwLoopbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.compiler = find_compiler()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        tmp_path = Path(cls.tmp.name)

        stubs_dir = tmp_path / "stubs"
        for rel_path, content in STUB_HEADERS.items():
            target = stubs_dir / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

        # Copy the real production headers/source verbatim into an isolated dir so
        # local sibling includes (remote_display.h) resolve to the host stubs while
        # compiling the unmodified SensecapAudioCodec implementation.
        src_dir = tmp_path / "src"
        src_dir.mkdir(parents=True, exist_ok=True)
        for name in ("config.h", "sensecap_audio_codec.h", "sensecap_audio_codec.cc"):
            shutil.copy2(WATCHER_DIR / name, src_dir / name)

        driver = tmp_path / "driver.cc"
        driver.write_text(TEST_DRIVER_CC, encoding="utf-8")

        def build(binary_name, defines):
            binary = str(tmp_path / binary_name)
            cmd = [
                cls.compiler,
                "-std=c++23",
                "-Wall",
                "-fsanitize=address,undefined",
                "-fno-sanitize-recover=undefined",
                f"-I{stubs_dir}",
                f"-I{src_dir}",
                *defines,
                str(src_dir / "sensecap_audio_codec.cc"),
                str(driver),
                "-o",
                binary,
            ]
            subprocess.run(cmd, check=True)
            return binary

        cls.bin_default = build("watcher-loopback-default", [])
        cls.bin_enabled = build(
            "watcher-loopback-enabled",
            ["-DWATCHER_EXPERIMENTAL_SW_LOOPBACK_AEC=1"],
        )
        cls.bin_tuned = build(
            "watcher-loopback-tuned",
            [
                "-DWATCHER_EXPERIMENTAL_SW_LOOPBACK_AEC=1",
                "-DWATCHER_SW_LOOPBACK_DELAY_MS=10",
                "-DWATCHER_SW_LOOPBACK_GAIN_NUM=3",
                "-DWATCHER_SW_LOOPBACK_GAIN_DEN=2",
            ],
        )

    def test_sw_loopback_enabled_impulse_ramp_delay_and_gain(self):
        subprocess.run([self.bin_enabled, "impulse_ramp_alignment"], check=True)

    def test_sw_loopback_enabled_custom_delay_and_gain_clamping(self):
        subprocess.run([self.bin_tuned, "impulse_ramp_alignment"], check=True)

    def test_sw_loopback_ring_buffer_wrap_around_and_overflow(self):
        subprocess.run([self.bin_enabled, "wrap_around_and_overflow"], check=True)

    def test_sw_loopback_output_disabled_zeros_ref_and_clears_residual(self):
        subprocess.run([self.bin_enabled, "output_disabled_clears_residual"], check=True)

    def test_default_disabled_mode_mono_passthrough(self):
        subprocess.run([self.bin_default, "default_mono_passthrough"], check=True)


if __name__ == "__main__":
    unittest.main()
