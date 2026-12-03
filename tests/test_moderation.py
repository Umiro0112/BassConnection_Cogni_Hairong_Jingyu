from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app as presence


class TextModerationTests(unittest.TestCase):
    def test_clear_text_is_allowed(self):
        self.assertIsNone(presence.find_blocked_content("I hope you have a peaceful day."))

    def test_english_profanity_and_threats_are_blocked(self):
        self.assertEqual(presence.find_blocked_content("f.u.c.k this"), "profanity")
        self.assertEqual(presence.find_blocked_content("FucR"), "profanity")
        self.assertEqual(presence.find_blocked_content("fuk"), "profanity")
        self.assertEqual(
            presence.find_blocked_content("I will kill you"),
            "threatening or harmful language",
        )

    def test_chinese_harmful_language_is_blocked(self):
        self.assertEqual(
            presence.find_blocked_content("你这个傻 逼"),
            "profanity or harmful language",
        )

    def test_similar_harmless_words_are_allowed(self):
        self.assertIsNone(presence.find_blocked_content("Good luck with your project"))
        self.assertIsNone(presence.find_blocked_content("A duck and a puck"))


class UploadModerationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.uploads = self.root / "uploads"
        self.uploads.mkdir()
        self.db = self.root / "postcards.json"
        self.db.write_text("[]\n", encoding="utf-8")
        self.old_uploads = presence.UPLOADS
        self.old_db = presence.DB
        presence.UPLOADS = self.uploads
        presence.DB = self.db
        presence.app.config.update(TESTING=True)
        self.client = presence.app.test_client()

    def tearDown(self):
        presence.UPLOADS = self.old_uploads
        presence.DB = self.old_db
        self.temp.cleanup()

    @staticmethod
    def fake_crop(_source: Path, destination: Path):
        destination.write_bytes(b"processed image")
        return True, "Postcard detected and straightened."

    def post_photo(self, path: str = "/api/upload"):
        return self.client.post(
            path,
            data={"photo": (io.BytesIO(b"original image"), "postcard.jpg")},
            content_type="multipart/form-data",
        )

    @patch.object(presence, "extract_postcard_text", return_value="Have a good day")
    @patch.object(presence, "extract_postcard", side_effect=fake_crop)
    def test_clear_postcard_is_saved(self, _crop, _ocr):
        response = self.post_photo()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["ok"])
        self.assertEqual(len(json.loads(self.db.read_text(encoding="utf-8"))), 1)

    @patch.object(presence, "extract_postcard_text", return_value="I will kill you")
    @patch.object(presence, "extract_postcard", side_effect=fake_crop)
    def test_harmful_postcard_is_rejected_and_deleted(self, _crop, _ocr):
        response = self.post_photo()
        payload = response.get_json()
        self.assertEqual(response.status_code, 422)
        self.assertEqual(payload["code"], "content_not_allowed")
        self.assertEqual(json.loads(self.db.read_text(encoding="utf-8")), [])
        self.assertEqual(list(self.uploads.iterdir()), [])

    @patch.object(presence, "extract_postcard_text", return_value="你这个傻逼")
    @patch.object(presence, "extract_postcard", side_effect=fake_crop)
    def test_no_javascript_form_shows_not_allowed_message(self, _crop, _ocr):
        response = self.post_photo("/upload")
        self.assertEqual(response.status_code, 422)
        self.assertIn(b"Postcard not allowed", response.data)
        self.assertIn(b"was not uploaded", response.data)


if __name__ == "__main__":
    unittest.main()
