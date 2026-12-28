#ifndef WATCHER_OPTION_SELECTOR_UI_H
#define WATCHER_OPTION_SELECTOR_UI_H

#include "display/lcd_display.h"

#include <esp_timer.h>
#include <atomic>
#include <functional>
#include <mutex>
#include <string>
#include <vector>

struct WatcherOptionItem {
    std::string label;
    std::string detail;
};

class WatcherOptionSelectorUi {
public:
    using SelectCallback =
        std::function<void(const std::string& id, int index, const std::string& action)>;
    using ActivityCallback = std::function<void()>;
    using IsEnglishProvider = std::function<bool()>;

    WatcherOptionSelectorUi(LcdDisplay* display, SelectCallback select_cb);
    ~WatcherOptionSelectorUi();

    void SetActivityCallback(ActivityCallback cb) { activity_cb_ = std::move(cb); }
    void SetIsEnglishProvider(IsEnglishProvider cb) { is_english_provider_ = std::move(cb); }

    void Show(const std::string& id, const std::string& title,
              const std::vector<WatcherOptionItem>& options, int timeout_sec = 45,
              const std::string& cancel_label = "");
    void Dismiss(const std::string& id = "");
    bool IsOpen() const { return is_open_.load(std::memory_order_acquire); }

    void OnKnobRotate(bool clockwise);
    void OnKnobClick();

private:
    struct CardWidgets {
        lv_obj_t* card = nullptr;
        lv_obj_t* badge = nullptr;
        lv_obj_t* badge_label = nullptr;
        lv_obj_t* title_label = nullptr;
        lv_obj_t* detail_label = nullptr;
    };

    void UpdateFocusLocked();
    void CloseLocked();
    void EmitSelection(const std::string& id, int index, const std::string& action);
    void OnCardClicked(int index);
    void OnCancelClicked();
    static void TimeoutTimerCallback(void* arg);

    LcdDisplay* display_ = nullptr;
    SelectCallback select_cb_;
    ActivityCallback activity_cb_;
    IsEnglishProvider is_english_provider_;

    mutable std::mutex mutex_;
    std::atomic<bool> is_open_{false};
    std::string active_id_;
    int focused_index_ = 0;  // 0..N-1 = option cards, N = cancel button
    int option_count_ = 0;
    bool is_dark_ = true;

    lv_obj_t* root_ = nullptr;
    lv_obj_t* list_ = nullptr;
    lv_obj_t* cancel_btn_ = nullptr;
    lv_obj_t* cancel_label_ = nullptr;
    std::vector<CardWidgets> cards_;

    esp_timer_handle_t timeout_timer_ = nullptr;
};

#endif  // WATCHER_OPTION_SELECTOR_UI_H
