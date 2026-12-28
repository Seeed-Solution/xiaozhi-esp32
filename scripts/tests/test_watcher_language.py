"""Exercise Watcher language code parsing, fallback, and UI language resolution on the host."""

import os
import shlex
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


class WatcherLanguageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiler = shlex.split(os.environ.get("CXX", "c++"))
        if not compiler or not shutil.which(compiler[0]):
            raise unittest.SkipTest("requires a host C++23 compiler")
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        build = Path(cls.directory.name)

        src = (ROOT / "main/boards/sensecap-watcher/watcher_settings_ui.cc").read_text()
        start = src.index("WatcherLanguageMode WatcherSettingsUi::DefaultLanguageMode()")
        end = src.index("\nWatcherUiLanguage WatcherSettingsUi::GetLanguage()", start)
        helpers = src[start:end]

        harness = textwrap.dedent(r'''
            #include <iostream>
            #include <string>

            enum class WatcherUiLanguage { Zh = 0, En = 1 };
            enum class WatcherLanguageMode { Zh = 0, En = 1, Auto = 2 };

            struct WatcherSettingsUi {
                static WatcherLanguageMode DefaultLanguageMode();
                static WatcherLanguageMode ParseLanguageCode(const std::string& code);
                static const char* LanguageModeToCode(WatcherLanguageMode mode);
                static WatcherUiLanguage ResolveUiLanguage(WatcherLanguageMode mode);
            };
        ''') + helpers + textwrap.dedent(r'''
            int main(int argc, char** argv) {
                std::string input = argc > 1 ? argv[1] : "";
                auto mode = WatcherSettingsUi::ParseLanguageCode(input);
                auto ui = WatcherSettingsUi::ResolveUiLanguage(mode);
                std::cout << WatcherSettingsUi::LanguageModeToCode(mode) << ","
                          << (ui == WatcherUiLanguage::Zh ? "zh" : "en") << "\n";
                return 0;
            }
        ''')
        (build / "watcher_lang.cc").write_text(harness)

        cls.binaries = {}
        for label, defines in [
            ("zh_cn", ["-DCONFIG_LANGUAGE_ZH_CN=1"]),
            ("zh_tw", ["-DCONFIG_LANGUAGE_ZH_TW=1"]),
            ("en_us", ["-DCONFIG_LANGUAGE_EN_US=1"]),
        ]:
            binary = build / f"watcher_lang_{label}"
            res = subprocess.run(
                compiler + ["-std=c++23", "-fno-exceptions", *defines,
                            str(build / "watcher_lang.cc"), "-o", str(binary)],
                capture_output=True, text=True,
            )
            if res.returncode:
                raise RuntimeError(f"Watcher language host compile failed ({label}):\n{res.stderr}")
            cls.binaries[label] = binary

    def eval_case(self, build_lang, nvs_value):
        res = subprocess.run(
            [str(self.binaries[build_lang]), nvs_value],
            capture_output=True, text=True, check=True,
        )
        code, ui = res.stdout.strip().split(",")
        return code, ui

    def test_valid_values_preserved(self):
        for build_lang, expected_auto_ui in [("zh_cn", "zh"), ("zh_tw", "zh"), ("en_us", "en")]:
            with self.subTest(build_lang=build_lang):
                self.assertEqual(self.eval_case(build_lang, "zh"), ("zh", "zh"))
                self.assertEqual(self.eval_case(build_lang, "en"), ("en", "en"))
                self.assertEqual(self.eval_case(build_lang, "auto"), ("auto", expected_auto_ui))

    def test_empty_and_invalid_values_fallback_to_compile_default(self):
        for bad in ("", "xx", "ZH", "en-US", "fr", "123"):
            with self.subTest(bad=bad):
                self.assertEqual(self.eval_case("zh_cn", bad), ("zh", "zh"))
                self.assertEqual(self.eval_case("zh_tw", bad), ("zh", "zh"))
                self.assertEqual(self.eval_case("en_us", bad), ("en", "en"))


if __name__ == "__main__":
    unittest.main()
