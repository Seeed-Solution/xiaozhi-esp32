#include "watcher_option_selector_ui.h"

#include "application.h"
#include "lvgl_theme.h"

#include <esp_log.h>

static const char* TAG = "WatcherOptionSelector";

LV_FONT_DECLARE(font_noto_sans_basic_20_4);
LV_FONT_DECLARE(font_noto_sans_basic_16_4);

namespace {

static constexpr int kScreenSize = 412;
static constexpr int kListW = 308;
static constexpr int kCardW = 282;
static constexpr int kCardRadius = 22;
static constexpr int kBadgeSize = 30;
static constexpr int kMaxOptions = 5;

struct SelectorPalette {
    lv_color_t bg;
    lv_color_t card;
    lv_color_t card_border;
    lv_color_t card_active;
    lv_color_t card_active_border;
    lv_color_t accent;
    lv_color_t on_accent;
    lv_color_t badge_bg;
    lv_color_t text_pri;
    lv_color_t text_sec;
    lv_color_t cancel_bg;
    lv_color_t cancel_border;
    lv_color_t cancel_active_bg;
    lv_color_t cancel_active_border;
};

SelectorPalette GetSelectorPalette(bool is_dark) {
    if (is_dark) {
        return {
            .bg = lv_color_hex(0x000000),
            .card = lv_color_hex(0x14171A),
            .card_border = lv_color_hex(0x2A323A),
            .card_active = lv_color_hex(0x0E2A22),
            .card_active_border = lv_color_hex(0x00E5A3),
            .accent = lv_color_hex(0x00E5A3),
            .on_accent = lv_color_hex(0x04231B),
            .badge_bg = lv_color_hex(0x242C34),
            .text_pri = lv_color_hex(0xFFFFFF),
            .text_sec = lv_color_hex(0x9BA3AC),
            .cancel_bg = lv_color_hex(0x1A1F24),
            .cancel_border = lv_color_hex(0x2F3841),
            .cancel_active_bg = lv_color_hex(0x3A1919),
            .cancel_active_border = lv_color_hex(0xFF6B6B),
        };
    }
    return {
        .bg = lv_color_hex(0xF5F7FA),
        .card = lv_color_hex(0xFFFFFF),
        .card_border = lv_color_hex(0xDCE2E8),
        .card_active = lv_color_hex(0xE6FAF3),
        .card_active_border = lv_color_hex(0x00B884),
        .accent = lv_color_hex(0x00B884),
        .on_accent = lv_color_hex(0xFFFFFF),
        .badge_bg = lv_color_hex(0xE8EEF4),
        .text_pri = lv_color_hex(0x111820),
        .text_sec = lv_color_hex(0x5C6773),
        .cancel_bg = lv_color_hex(0xFFFFFF),
        .cancel_border = lv_color_hex(0xCFD7DF),
        .cancel_active_bg = lv_color_hex(0xFDECEC),
        .cancel_active_border = lv_color_hex(0xE5484D),
    };
}

bool IsAsciiPrintable(const std::string& s) {
    for (unsigned char c : s) {
        if (c < 0x20 || c > 0x7E) {
            return false;
        }
    }
    return true;
}

}  // namespace

WatcherOptionSelectorUi::WatcherOptionSelectorUi(LcdDisplay* display, SelectCallback select_cb)
    : display_(display), select_cb_(std::move(select_cb)) {
    esp_timer_create_args_t timer_args = {
        .callback = TimeoutTimerCallback,
        .arg = this,
        .dispatch_method = ESP_TIMER_TASK,
        .name = "opt_sel_to",
        .skip_unhandled_events = true,
    };
    esp_timer_create(&timer_args, &timeout_timer_);
}

WatcherOptionSelectorUi::~WatcherOptionSelectorUi() {
    if (timeout_timer_ != nullptr) {
        esp_timer_stop(timeout_timer_);
        esp_timer_delete(timeout_timer_);
        timeout_timer_ = nullptr;
    }
    Dismiss("");
}

void WatcherOptionSelectorUi::TimeoutTimerCallback(void* arg) {
    auto* self = static_cast<WatcherOptionSelectorUi*>(arg);
    if (!self->IsOpen()) {
        return;
    }
    // Run LVGL teardown and protocol notification on the main application loop
    Application::GetInstance().Schedule([self]() {
        std::string timed_out_id;
        {
            std::lock_guard<std::mutex> lock(self->mutex_);
            if (!self->is_open_.load(std::memory_order_acquire)) {
                return;
            }
            timed_out_id = self->active_id_;
        }
        ESP_LOGI(TAG, "Option selector timed out: id=%s", timed_out_id.c_str());
        self->Dismiss(timed_out_id);
        self->EmitSelection(timed_out_id, -1, "timeout");
    });
}

void WatcherOptionSelectorUi::Show(const std::string& id, const std::string& title,
                                   const std::vector<WatcherOptionItem>& options, int timeout_sec,
                                   const std::string& cancel_label) {
    if (display_ == nullptr || options.empty()) {
        return;
    }
    if (activity_cb_) {
        activity_cb_();
    }

    const int count = std::min(static_cast<int>(options.size()), kMaxOptions);
    if (timeout_sec <= 0 || timeout_sec > 120) {
        timeout_sec = 45;
    }

    const lv_font_t* cjk_font = &font_noto_sans_basic_20_4;
    bool dark = true;
    if (auto* theme = static_cast<LvglTheme*>(display_->GetTheme())) {
        dark = (theme->name() == "dark");
        if (theme->text_font() && theme->text_font()->font() != nullptr) {
            cjk_font = theme->text_font()->font();
        }
    }
    const auto pal = GetSelectorPalette(dark);

    {
        DisplayLockGuard lvgl_lock(display_);
        std::lock_guard<std::mutex> lock(mutex_);
        CloseLocked();

        is_dark_ = dark;
        active_id_ = id;
        option_count_ = count;
        focused_index_ = 0;

        root_ = lv_obj_create(lv_layer_top());
        lv_obj_set_size(root_, kScreenSize, kScreenSize);
        lv_obj_align(root_, LV_ALIGN_CENTER, 0, 0);
        lv_obj_set_style_bg_color(root_, pal.bg, 0);
        lv_obj_set_style_bg_opa(root_, LV_OPA_COVER, 0);
        lv_obj_set_style_border_width(root_, 0, 0);
        lv_obj_set_style_radius(root_, 0, 0);
        lv_obj_set_style_pad_all(root_, 0, 0);
        lv_obj_remove_flag(
            root_, static_cast<lv_obj_flag_t>(LV_OBJ_FLAG_SCROLLABLE | LV_OBJ_FLAG_GESTURE_BUBBLE));

        const bool is_english = is_english_provider_ && is_english_provider_();
        const char* default_title = is_english ? "Select Option" : "请选择物料";
        const char* default_cancel = is_english ? "Cancel" : "取消";

        // Header title inside circular bezel
        lv_obj_t* header = lv_label_create(root_);
        lv_label_set_text(header, title.empty() ? default_title : title.c_str());
        lv_obj_set_width(header, 236);
        lv_label_set_long_mode(header, LV_LABEL_LONG_SCROLL_CIRCULAR);
        lv_obj_set_style_text_align(header, LV_TEXT_ALIGN_CENTER, 0);
        lv_obj_set_style_text_font(header, cjk_font, 0);
        lv_obj_set_style_text_color(header, pal.text_pri, 0);
        lv_obj_align(header, LV_ALIGN_TOP_MID, 0, 26);

        // Scrollable option cards list
        list_ = lv_obj_create(root_);
        lv_obj_set_size(list_, kListW, 256);
        lv_obj_align(list_, LV_ALIGN_TOP_MID, 0, 74);
        lv_obj_set_style_bg_opa(list_, LV_OPA_TRANSP, 0);
        lv_obj_set_style_border_width(list_, 0, 0);
        lv_obj_set_style_pad_top(list_, 4, 0);
        lv_obj_set_style_pad_bottom(list_, 8, 0);
        lv_obj_set_style_pad_hor(list_, 12, 0);
        lv_obj_set_style_pad_row(list_, 10, 0);
        lv_obj_set_flex_flow(list_, LV_FLEX_FLOW_COLUMN);
        lv_obj_set_flex_align(list_, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_CENTER,
                              LV_FLEX_ALIGN_CENTER);
        lv_obj_set_scroll_dir(list_, LV_DIR_VER);
        lv_obj_set_scrollbar_mode(list_, LV_SCROLLBAR_MODE_OFF);
        lv_obj_remove_flag(list_, LV_OBJ_FLAG_GESTURE_BUBBLE);

        cards_.clear();
        cards_.reserve(count);

        for (int i = 0; i < count; ++i) {
            const auto& opt = options[i];
            const bool has_detail = !opt.detail.empty();

            lv_obj_t* card = lv_obj_create(list_);
            lv_obj_set_size(card, kCardW, has_detail ? 74 : 62);
            lv_obj_set_style_radius(card, kCardRadius, 0);
            lv_obj_set_style_pad_hor(card, 12, 0);
            lv_obj_set_style_pad_ver(card, 8, 0);
            lv_obj_set_style_pad_column(card, 10, 0);
            lv_obj_set_flex_flow(card, LV_FLEX_FLOW_ROW);
            lv_obj_set_flex_align(card, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_CENTER,
                                  LV_FLEX_ALIGN_CENTER);
            lv_obj_remove_flag(card, LV_OBJ_FLAG_SCROLLABLE);
            lv_obj_add_flag(card, LV_OBJ_FLAG_CLICKABLE);

            // Circular ordinal badge (1, 2, 3...)
            lv_obj_t* badge = lv_obj_create(card);
            lv_obj_set_size(badge, kBadgeSize, kBadgeSize);
            lv_obj_set_style_radius(badge, LV_RADIUS_CIRCLE, 0);
            lv_obj_set_style_border_width(badge, 0, 0);
            lv_obj_set_style_pad_all(badge, 0, 0);
            lv_obj_remove_flag(
                badge, static_cast<lv_obj_flag_t>(LV_OBJ_FLAG_SCROLLABLE | LV_OBJ_FLAG_CLICKABLE));

            lv_obj_t* badge_lbl = lv_label_create(badge);
            char num_buf[8];
            snprintf(num_buf, sizeof(num_buf), "%d", i + 1);
            lv_label_set_text(badge_lbl, num_buf);
            lv_obj_set_style_text_font(badge_lbl, &font_noto_sans_basic_20_4, 0);
            lv_obj_center(badge_lbl);

            // Text container (label + optional subtitle)
            lv_obj_t* text_col = lv_obj_create(card);
            lv_obj_set_flex_grow(text_col, 1);
            lv_obj_set_height(text_col, LV_SIZE_CONTENT);
            lv_obj_set_style_bg_opa(text_col, LV_OPA_TRANSP, 0);
            lv_obj_set_style_border_width(text_col, 0, 0);
            lv_obj_set_style_pad_all(text_col, 0, 0);
            lv_obj_set_style_pad_row(text_col, 2, 0);
            lv_obj_set_flex_flow(text_col, LV_FLEX_FLOW_COLUMN);
            lv_obj_remove_flag(text_col, static_cast<lv_obj_flag_t>(LV_OBJ_FLAG_SCROLLABLE |
                                                                    LV_OBJ_FLAG_CLICKABLE));

            lv_obj_t* title_lbl = lv_label_create(text_col);
            lv_label_set_text(title_lbl, opt.label.c_str());
            lv_obj_set_width(title_lbl, kCardW - kBadgeSize - 42);
            lv_label_set_long_mode(title_lbl, LV_LABEL_LONG_SCROLL_CIRCULAR);
            lv_obj_set_style_text_font(title_lbl, cjk_font, 0);

            lv_obj_t* detail_lbl = nullptr;
            if (has_detail) {
                detail_lbl = lv_label_create(text_col);
                lv_label_set_text(detail_lbl, opt.detail.c_str());
                lv_obj_set_width(detail_lbl, kCardW - kBadgeSize - 42);
                lv_label_set_long_mode(detail_lbl, LV_LABEL_LONG_DOT);
                lv_obj_set_style_text_font(
                    detail_lbl,
                    IsAsciiPrintable(opt.detail) ? &font_noto_sans_basic_16_4 : cjk_font, 0);
                lv_obj_set_style_text_color(detail_lbl, pal.text_sec, 0);
            }

            // Store index in user_data via small offset encoding? Instead attach callback with
            // pointer to `this` and read child index inside `list_` cleanly (no leak!).
            lv_obj_add_event_cb(
                card,
                [](lv_event_t* e) {
                    auto* self = static_cast<WatcherOptionSelectorUi*>(lv_event_get_user_data(e));
                    lv_obj_t* target = static_cast<lv_obj_t*>(lv_event_get_current_target(e));
                    int idx = static_cast<int>(lv_obj_get_index(target));
                    self->OnCardClicked(idx);
                },
                LV_EVENT_CLICKED, this);

            cards_.push_back({card, badge, badge_lbl, title_lbl, detail_lbl});
        }

        // Bottom cancel pill inside circular bezel
        cancel_btn_ = lv_obj_create(root_);
        lv_obj_set_size(cancel_btn_, 144, 46);
        lv_obj_align(cancel_btn_, LV_ALIGN_BOTTOM_MID, 0, -24);
        lv_obj_set_style_radius(cancel_btn_, 23, 0);
        lv_obj_set_style_pad_all(cancel_btn_, 0, 0);
        lv_obj_remove_flag(cancel_btn_, LV_OBJ_FLAG_SCROLLABLE);
        lv_obj_add_flag(cancel_btn_, LV_OBJ_FLAG_CLICKABLE);

        cancel_label_ = lv_label_create(cancel_btn_);
        lv_label_set_text(cancel_label_,
                          cancel_label.empty() ? default_cancel : cancel_label.c_str());
        lv_obj_set_style_text_font(cancel_label_, cjk_font, 0);
        lv_obj_center(cancel_label_);

        lv_obj_add_event_cb(
            cancel_btn_,
            [](lv_event_t* e) {
                auto* self = static_cast<WatcherOptionSelectorUi*>(lv_event_get_user_data(e));
                self->OnCancelClicked();
            },
            LV_EVENT_CLICKED, this);

        is_open_.store(true, std::memory_order_release);
        UpdateFocusLocked();
    }

    if (timeout_timer_ != nullptr) {
        esp_timer_stop(timeout_timer_);
        esp_timer_start_once(timeout_timer_, static_cast<uint64_t>(timeout_sec) * 1000000ULL);
    }

    ESP_LOGI(TAG, "Showing option selector id=%s count=%d timeout=%ds", id.c_str(), count,
             timeout_sec);
}

void WatcherOptionSelectorUi::Dismiss(const std::string& id) {
    if (!IsOpen()) {
        return;
    }
    if (timeout_timer_ != nullptr) {
        esp_timer_stop(timeout_timer_);
    }
    if (display_ == nullptr) {
        return;
    }
    DisplayLockGuard lvgl_lock(display_);
    std::lock_guard<std::mutex> lock(mutex_);
    if (!is_open_.load(std::memory_order_acquire)) {
        return;
    }
    if (!id.empty() && id != active_id_) {
        return;
    }
    CloseLocked();
}

void WatcherOptionSelectorUi::CloseLocked() {
    is_open_.store(false, std::memory_order_release);
    if (root_ != nullptr) {
        lv_obj_del(root_);
        root_ = nullptr;
    }
    list_ = nullptr;
    cancel_btn_ = nullptr;
    cancel_label_ = nullptr;
    cards_.clear();
    active_id_.clear();
    option_count_ = 0;
    focused_index_ = 0;
}

void WatcherOptionSelectorUi::UpdateFocusLocked() {
    const auto pal = GetSelectorPalette(is_dark_);
    for (int i = 0; i < static_cast<int>(cards_.size()); ++i) {
        const bool active = (i == focused_index_);
        auto& cw = cards_[i];
        lv_obj_set_style_bg_color(cw.card, active ? pal.card_active : pal.card, 0);
        lv_obj_set_style_border_color(cw.card, active ? pal.card_active_border : pal.card_border,
                                      0);
        lv_obj_set_style_border_width(cw.card, active ? 2 : 1, 0);
        lv_obj_set_style_bg_color(cw.badge, active ? pal.accent : pal.badge_bg, 0);
        lv_obj_set_style_text_color(cw.badge_label, active ? pal.on_accent : pal.text_sec, 0);
        lv_obj_set_style_text_color(cw.title_label, pal.text_pri, 0);
        if (active) {
            lv_obj_scroll_to_view(cw.card, LV_ANIM_ON);
        }
    }
    if (cancel_btn_ != nullptr) {
        const bool cancel_active = (focused_index_ == option_count_);
        lv_obj_set_style_bg_color(cancel_btn_, cancel_active ? pal.cancel_active_bg : pal.cancel_bg,
                                  0);
        lv_obj_set_style_border_color(
            cancel_btn_, cancel_active ? pal.cancel_active_border : pal.cancel_border, 0);
        lv_obj_set_style_border_width(cancel_btn_, cancel_active ? 2 : 1, 0);
        lv_obj_set_style_text_color(cancel_label_,
                                    cancel_active ? pal.cancel_active_border : pal.text_sec, 0);
    }
}

void WatcherOptionSelectorUi::OnKnobRotate(bool clockwise) {
    if (!IsOpen() || display_ == nullptr) {
        return;
    }
    if (activity_cb_) {
        activity_cb_();
    }
    DisplayLockGuard lvgl_lock(display_);
    std::lock_guard<std::mutex> lock(mutex_);
    if (!is_open_.load(std::memory_order_acquire) || option_count_ <= 0) {
        return;
    }
    const int total_slots = option_count_ + 1;  // options + cancel button
    // On Watcher, clockwise rotates down/next? Match WatcherSettingsUi: clockwise moves forward.
    focused_index_ = (focused_index_ + (clockwise ? 1 : (total_slots - 1))) % total_slots;
    UpdateFocusLocked();
}

void WatcherOptionSelectorUi::OnKnobClick() {
    if (!IsOpen() || display_ == nullptr) {
        return;
    }
    if (activity_cb_) {
        activity_cb_();
    }
    std::string id;
    int selected = -1;
    std::string action = "cancel";
    {
        DisplayLockGuard lvgl_lock(display_);
        std::lock_guard<std::mutex> lock(mutex_);
        if (!is_open_.load(std::memory_order_acquire)) {
            return;
        }
        id = active_id_;
        if (focused_index_ >= 0 && focused_index_ < option_count_) {
            selected = focused_index_;
            action = "select";
        }
        if (timeout_timer_ != nullptr) {
            esp_timer_stop(timeout_timer_);
        }
        CloseLocked();
    }
    ESP_LOGI(TAG, "Knob confirmed: id=%s index=%d action=%s", id.c_str(), selected, action.c_str());
    EmitSelection(id, selected, action);
}

void WatcherOptionSelectorUi::OnCardClicked(int index) {
    // Called inside LVGL event callback (display lock already held by LVGL task!).
    // Use lv_obj_delete_async so LVGL finishes processing this click event safely.
    if (activity_cb_) {
        activity_cb_();
    }
    std::string id;
    bool valid = false;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (is_open_.load(std::memory_order_acquire) && index >= 0 && index < option_count_) {
            id = active_id_;
            valid = true;
            if (timeout_timer_ != nullptr) {
                esp_timer_stop(timeout_timer_);
            }
            is_open_.store(false, std::memory_order_release);
            if (root_ != nullptr) {
                lv_obj_delete_async(root_);
                root_ = nullptr;
            }
            list_ = nullptr;
            cancel_btn_ = nullptr;
            cancel_label_ = nullptr;
            cards_.clear();
            active_id_.clear();
            option_count_ = 0;
            focused_index_ = 0;
        }
    }
    if (valid) {
        ESP_LOGI(TAG, "Touch selected: id=%s index=%d", id.c_str(), index);
        EmitSelection(id, index, "select");
    }
}

void WatcherOptionSelectorUi::OnCancelClicked() {
    // Called inside LVGL event callback (display lock already held by LVGL task!).
    if (activity_cb_) {
        activity_cb_();
    }
    std::string id;
    bool valid = false;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (is_open_.load(std::memory_order_acquire)) {
            id = active_id_;
            valid = true;
            if (timeout_timer_ != nullptr) {
                esp_timer_stop(timeout_timer_);
            }
            is_open_.store(false, std::memory_order_release);
            if (root_ != nullptr) {
                lv_obj_delete_async(root_);
                root_ = nullptr;
            }
            list_ = nullptr;
            cancel_btn_ = nullptr;
            cancel_label_ = nullptr;
            cards_.clear();
            active_id_.clear();
            option_count_ = 0;
            focused_index_ = 0;
        }
    }
    if (valid) {
        ESP_LOGI(TAG, "Touch cancelled: id=%s", id.c_str());
        EmitSelection(id, -1, "cancel");
    }
}

void WatcherOptionSelectorUi::EmitSelection(const std::string& id, int index,
                                            const std::string& action) {
    if (select_cb_) {
        select_cb_(id, index, action);
    }
}
