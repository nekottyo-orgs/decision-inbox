import unittest
import string
from app import _sanitize_wake_failure_reason

class TestSanitizeWakeFailureReason(unittest.TestCase):
    def test_control_characters(self):
        # ESC, NUL, line separator, paragraph separator, bidi controls
        control_chars = [
            '\x1b',        # ESC
            '\x00',        # NUL
            '\u2028',      # LINE SEPARATOR
            '\u2029',      # PARAGRAPH SEPARATOR
            '\u202a',      # LRE
            '\u202b',      # RLE
            '\u202c',      # PDF
            '\u202d',      # LRO
            '\u202e',      # RLO
            '\u2066',      # LRI
            '\u2067',      # RLI
            '\u2068',      # FSI
            '\u2069',      # PDI
        ]
        input_str = 'prefix' + ''.join(control_chars) + 'suffix'
        sanitized = _sanitize_wake_failure_reason(input_str)
        # Ensure no control characters remain
        for ch in control_chars:
            self.assertNotIn(ch, sanitized)
        # Ensure that spaces collapse to a single space between words
        self.assertIn('prefix suffix', sanitized)
        # Length should be within limit (200)
        self.assertLessEqual(len(sanitized), 200)

    def test_truncation(self):
        long_reason = 'a' * 250
        sanitized = _sanitize_wake_failure_reason(long_reason)
        self.assertTrue(sanitized.endswith('...'))
        self.assertLessEqual(len(sanitized), 200)

if __name__ == '__main__':
    unittest.main()
