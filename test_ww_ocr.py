from unittest import TestCase, main
from unittest.mock import Mock, patch

import numpy as np

from ww_ocr import CDReader, highlight_mask


class TestOCR(TestCase):
    def setUp(self):
        self.reader = CDReader.__new__(CDReader)
        self.image = np.full((44, 160, 3), 238, np.uint8)
        self.image[10:34, 42:46] = 255
        self.image[10:34, 76:80] = 255

    def test_primary_and_nfkc(self):
        self.reader.recognize = Mock(return_value='７．４')
        with patch('ww_ocr.highlight_mask') as top:
            self.assertEqual(self.reader.cooldown(self.image), 7.4)
            top.assert_not_called()
        self.reader.recognize.assert_called_once()
        self.assertTrue(self.reader.recognize.call_args.args[0][12, 42])

    def test_dark_fallback(self):
        self.image[self.image == 255] = 35
        self.reader.recognize = Mock(side_effect=['', '12.6'])
        with patch('ww_ocr.highlight_mask') as top:
            self.assertEqual(self.reader.cooldown(self.image), 12.6)
            top.assert_not_called()
        self.assertTrue(self.reader.recognize.call_args.args[0][12, 42])

    def test_specular_highlights(self):
        self.image[self.image == 238] = 246
        self.image[8:35, 55:60, :2] = 255
        self.reader.recognize = Mock(side_effect=['', '３．２'])
        with patch('ww_ocr.highlight_mask', wraps=highlight_mask) as top:
            self.assertEqual(self.reader.cooldown(self.image), 3.2)
            np.testing.assert_array_equal(top.call_args.args[0], self.image.min(-1))
        result = self.reader.recognize.call_args.args[0]
        self.assertTrue(result[15, 42])
        self.assertFalse(result[16, 56])

    def test_plain_image_no_retry(self):
        self.reader.recognize = Mock(return_value='123.4')
        self.assertIsNone(self.reader.cooldown(np.zeros_like(self.image)))
        self.reader.recognize.assert_called_once()


if __name__ == '__main__':
    main()
