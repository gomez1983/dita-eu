"""Testes do vocabulário personalizado: filtro, prompts, motores, config e UI."""
import copy
import io
import json
import os
import tempfile
import unittest
import wave
from unittest.mock import Mock, patch

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt5 import QtGui, QtWidgets

import config_manager
import local_transcriber
import transcriber
import vocabulary
from settings_ui import SettingsWindow


def _make_wav() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(np.zeros(4000, dtype=np.int16).tobytes())
    return buf.getvalue()


class VocabularyFilterTests(unittest.TestCase):
    def test_default_vocabulary_corrects_all_preconfigured_words(self):
        vf = vocabulary.VocabularyFilter(vocabulary.default_vocabulary(), enabled=True)
        text = (
            "Falei com o Práter, Reiter e o Gleson sobre o projeto da movie e Múvio "
            "para a Ginomoto (agir no mundo) usando o Cloud e o Cláudio."
        )
        expected = (
            "Falei com o Prytter, Prytter e o Gleibson sobre o projeto da Moove e Moove "
            "para a Ajinomoto (Ajinomoto) usando o Claude e o Cláudio."
        )
        self.assertEqual(vf.apply(text), expected)

    def test_whole_word_boundaries_prevent_false_positives(self):
        vf = vocabulary.VocabularyFilter(vocabulary.default_vocabulary(), enabled=True)
        text = "Coloquei o prato de prata na prateleira vendo movies sobre clouds."
        self.assertEqual(vf.apply(text), text)

    def test_punctuation_and_case_handling(self):
        vf = vocabulary.VocabularyFilter(
            [
                {"term": "Prytter", "aliases": ["prater"]},
                {"term": "código", "aliases": ["codgo"]},
            ],
            enabled=True,
        )
        self.assertEqual(
            vf.apply("(prater), prytter! Codgo limpo, codgo rápido, CODGO."),
            "(Prytter), Prytter! Código limpo, código rápido, CÓDIGO.",
        )

    def test_multiword_longest_match_and_single_pass_no_chaining(self):
        vf = vocabulary.VocabularyFilter(
            [
                {"term": "Claude Code", "aliases": ["cloud code"]},
                {"term": "Claude", "aliases": ["cloud"]},
                {"term": "Beta", "aliases": ["alfa"]},
                {"term": "Gama", "aliases": ["beta"]},
            ],
            enabled=True,
        )
        self.assertEqual(vf.apply("Usei cloud code e cloud hoje."), "Usei Claude Code e Claude hoje.")
        self.assertEqual(vf.apply("alfa vira beta"), "Beta vira Gama")

    def test_disabled_filter_is_noop(self):
        vf = vocabulary.VocabularyFilter(vocabulary.default_vocabulary(), enabled=False)
        self.assertFalse(vf.active)
        self.assertEqual(vf.apply("prater gleson movie cloud ginomoto"), "prater gleson movie cloud ginomoto")
        self.assertEqual(vf.whisper_prompt("Base."), "Base.")
        self.assertEqual(vf.gemini_instruction("Base."), "Base.")

    def test_whisper_prompt_respects_budget_and_never_truncates_mid_term(self):
        entries = [{"term": f"TermoEspecifico{i}", "aliases": []} for i in range(40)]
        vf = vocabulary.VocabularyFilter(entries, enabled=True)
        prompt = vf.whisper_prompt("Base.", max_chars=90)
        self.assertLessEqual(len(prompt), 90)
        self.assertTrue(prompt.startswith("Base. Vocabulário: TermoEspecifico0"))
        self.assertTrue(prompt.endswith("."))

    def test_gemini_instruction_includes_terms_and_phonetic_hints(self):
        vf = vocabulary.VocabularyFilter(vocabulary.default_vocabulary(), enabled=True)
        instr = vf.gemini_instruction("Transcreva.")
        self.assertIn("Prytter (pode soar como: prater", instr)
        self.assertIn("Ajinomoto (pode soar como: ginomoto", instr)

    def test_normalize_deduplicates_terms_and_aliases(self):
        normalized = vocabulary.normalize_vocabulary([
            {"term": "  Prytter ", "aliases": "prater, PRÁTER, prytter, priter"},
            {"term": "prytter", "aliases": ["praiter", "prater"]},
            {"term": "   ", "aliases": ["x"]},
        ])
        self.assertEqual(len(normalized), 1)
        self.assertEqual(normalized[0]["term"], "prytter")
        self.assertEqual(normalized[0]["aliases"], ["prater", "priter", "praiter"])


class VocabularyConfigTests(unittest.TestCase):
    def test_legacy_config_without_vocabulary_gets_defaults_and_empty_persists(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            env_path = os.path.join(tmp, ".env")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"engine": "groq", "theme": "dark"}, f)

            with patch.object(config_manager, "CONFIG_FILE", cfg_path), \
                 patch.object(config_manager, "ENV_FILE", env_path), \
                 patch.object(config_manager, "is_windows_autostart_enabled", return_value=False):
                loaded = config_manager.load_config()
                self.assertTrue(loaded["vocabulary_enabled"])
                terms = [item["term"] for item in loaded["vocabulary"]]
                self.assertEqual(terms, ["Prytter", "Gleibson", "Moove", "Claude", "Ajinomoto"])

                loaded["vocabulary"] = []
                config_manager.save_config(loaded)
                reloaded = config_manager.load_config()
                self.assertEqual(reloaded["vocabulary"], [])


class VocabularyEngineIntegrationTests(unittest.TestCase):
    def test_groq_dictation_and_transform_use_vocabulary_in_prompt_and_postprocess(self):
        groq = transcriber.GroqTranscriber(
            api_key="k",
            vocabulary=vocabulary.default_vocabulary(),
            vocabulary_enabled=True,
        )
        with patch("transcriber.requests.post") as post:
            post.return_value = Mock(status_code=200, json=Mock(return_value={"text": "Oi prater do cloud"}))
            self.assertEqual(groq.transcribe(b"wav"), "Oi Prytter do Claude")
            sent_prompt = post.call_args.kwargs["data"]["prompt"]
            self.assertIn("Prytter", sent_prompt)
            self.assertIn("Ajinomoto", sent_prompt)

            post.reset_mock()
            post.side_effect = [
                Mock(status_code=200, json=Mock(return_value={"text": "troque o nome para gleson e ginomoto"})),
                Mock(status_code=200, json=Mock(return_value={"choices": [{"message": {"content": "Texto final"}}]})),
            ]
            self.assertEqual(groq.transform_text("Original", b"wav"), "Texto final")
            first, second = post.call_args_list
            self.assertIn("Gleibson", first.kwargs["data"]["prompt"])
            self.assertEqual(second.kwargs["json"]["messages"][0]["content"], transcriber.TRANSFORM_SYSTEM_PROMPT)
            self.assertIn(
                "[COMANDO_DE_VOZ]\ntroque o nome para Gleibson e Ajinomoto",
                second.kwargs["json"]["messages"][1]["content"],
            )

    def test_gemini_dictation_and_transform_use_vocabulary_in_instruction_and_postprocess(self):
        with patch("transcriber.genai.Client") as client_factory:
            generate = client_factory.return_value.models.generate_content
            gemini = transcriber.GeminiTranscriber(
                api_key="k",
                vocabulary=vocabulary.default_vocabulary(),
                vocabulary_enabled=True,
            )
            generate.return_value = Mock(text="Reunião na movie com o gleson.")
            self.assertEqual(gemini.transcribe(b"wav"), "Reunião na Moove com o Gleibson.")
            self.assertIn("Ajinomoto", generate.call_args.kwargs["config"].system_instruction)

            generate.reset_mock()
            generate.side_effect = [
                Mock(text="coloque o nome prater"),
                Mock(text="Texto reescrito"),
            ]
            self.assertEqual(gemini.transform_text("Original", b"wav"), "Texto reescrito")
            first, second = generate.call_args_list
            self.assertIn("Prytter", first.kwargs["config"].system_instruction)
            self.assertEqual(second.kwargs["config"].system_instruction, transcriber.TRANSFORM_SYSTEM_PROMPT)
            self.assertIn("[COMANDO_DE_VOZ]\ncoloque o nome Prytter", second.kwargs["contents"][0])

    def test_local_transcriber_injects_initial_prompt_and_applies_filter(self):
        lt = local_transcriber.LocalTranscriber(
            "base",
            vocabulary=vocabulary.default_vocabulary(),
            vocabulary_enabled=True,
        )
        model = Mock()
        model.transcribe.return_value = ([Mock(text=" falei com o prater da movie ")], None)
        lt._model, lt._device = model, "cpu"
        with patch.object(local_transcriber.LocalTranscriber, "ready", new=True):
            result = lt.transcribe(_make_wav())
        self.assertEqual(result, "falei com o Prytter da Moove")
        self.assertIn("Prytter", model.transcribe.call_args.kwargs["initial_prompt"])

    def test_engine_applies_vocabulary_before_custom_style_and_translation(self):
        engine = transcriber.TranscriptionEngine(
            engine_type="groq",
            groq_api_key="k",
            vocabulary=vocabulary.default_vocabulary(),
            vocabulary_enabled=True,
        )
        engine.groq_engine = Mock(api_key="k")
        engine.groq_engine.transcribe.return_value = "manda pro prater da movie"
        engine.groq_engine.apply_custom_style.return_value = "Estilizado"
        engine.groq_engine.translate_text.return_value = "Translated"

        self.assertEqual(engine.transcribe(b"wav", target_lang="custom", custom_prompt="Formal"), "Estilizado")
        engine.groq_engine.apply_custom_style.assert_called_once_with("manda pro Prytter da Moove", "Formal")

        self.assertEqual(engine.transcribe(b"wav", target_lang="en"), "Translated")
        engine.groq_engine.translate_text.assert_called_once_with("manda pro Prytter da Moove", "en")


class VocabularySettingsUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        for name in ("segoeui.ttf", "segoeuib.ttf", "seguisb.ttf", "seguisym.ttf"):
            path = os.path.join(os.environ.get("WINDIR", "C:/Windows"), "Fonts", name)
            if os.path.exists(path):
                QtGui.QFontDatabase.addApplicationFont(path)

    def setUp(self):
        self.save_patch = patch("settings_ui.config_manager.save_config")
        self.autostart_patch = patch("settings_ui.config_manager.set_windows_autostart")
        self.save = self.save_patch.start()
        self.autostart_patch.start()
        self.addCleanup(self.save_patch.stop)
        self.addCleanup(self.autostart_patch.stop)
        config = copy.deepcopy(config_manager.DEFAULT_CONFIG)
        with patch("settings_ui.sd.query_devices", return_value=[]):
            self.window = SettingsWindow(config)
        self.window.show()
        self.app.processEvents()

    def tearDown(self):
        self.window.hide()
        self.window.deleteLater()
        self.app.processEvents()

    def test_add_edit_remove_toggle_and_reset_vocabulary_inline(self):
        emitted = []
        self.window.config_saved.connect(lambda cfg: emitted.append(copy.deepcopy(cfg)))

        self.assertEqual(len(self.window.config["vocabulary"]), 5)
        self.assertEqual(self.window.vocab_count_badge.text(), "5 termos")
        self.assertTrue(self.window.vocab_body.isVisible())

        # Adicionar novo termo
        self.window.vocab_term_input.setText("Supabase")
        self.window.vocab_aliases_input.setText("superbase, supa base")
        self.window.btn_vocab_add.click()
        self.assertEqual(len(self.window.config["vocabulary"]), 6)
        self.assertEqual(self.window.vocab_count_badge.text(), "6 termos")
        self.assertEqual(emitted[-1]["vocabulary"][-1], {"term": "Supabase", "aliases": ["superbase", "supa base"]})

        # Editar termo existente
        _box, btn_edit, _btn_rm = self.window._vocab_rows[-1]
        btn_edit.click()
        self.assertEqual(self.window.vocab_term_input.text(), "Supabase")
        self.assertTrue(self.window.btn_vocab_cancel.isVisible())
        self.window.vocab_aliases_input.setText("superbase, supa base, subbase")
        self.window.btn_vocab_add.click()
        self.assertEqual(self.window.config["vocabulary"][-1]["aliases"], ["superbase", "supa base", "subbase"])
        self.assertFalse(self.window.btn_vocab_cancel.isVisible())

        # Remover termo
        _box, _btn_edit, btn_rm = self.window._vocab_rows[-1]
        btn_rm.click()
        self.assertEqual(len(self.window.config["vocabulary"]), 5)

        # Desativar toggle oculta o corpo, mas preserva os termos
        self.window.vocab_enabled_switch.click()
        self.assertFalse(self.window.config["vocabulary_enabled"])
        self.assertTrue(self.window.vocab_body.isHidden())
        self.assertEqual(self.window.vocab_count_badge.text(), "Desativado")
        self.assertEqual(len(self.window.config["vocabulary"]), 5)

        # Reativar e restaurar padrões
        self.window.vocab_enabled_switch.click()
        self.assertTrue(self.window.vocab_body.isVisible())
        self.window._remove_vocab_entry(0)
        self.assertEqual(len(self.window.config["vocabulary"]), 4)
        self.window.btn_vocab_reset.click()
        self.assertEqual(len(self.window.config["vocabulary"]), 5)


if __name__ == "__main__":
    unittest.main()
