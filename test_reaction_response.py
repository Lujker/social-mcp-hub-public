import unittest

from reactions import RunnerError, _reaction_response


class ReactionResponseTests(unittest.TestCase):
    def test_only_plain_reply_or_skip(self):
        self.assertIsNone(_reaction_response('{"action":"skip"}'))
        self.assertEqual(_reaction_response('{"action":"reply","text":"Да"}'), 'Да')
        for bad in ('{}', 'null', '[]', 'Нет', '{"action":"reply","text":"  "}',
                    '{"action":"reply","text":"ok","chat_id":"other"}',
                    '{"action":"skip","text":"still send"}', r'{"action":"reply","text":"\ud800"}'):
            with self.subTest(bad=bad), self.assertRaises(RunnerError):
                _reaction_response(bad)
