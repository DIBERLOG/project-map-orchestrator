"""Production Evolution knobs are finite, safety policy unchanged, model identity exact."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from studio import qwen, specialists

class EvolutionProductionTests(unittest.TestCase):
    @patch('studio.qwen._ollama')
    def test_exact_local_model_digest(self,http):
        tag='qwen3:8b';digest='a'*64
        good={'name':tag,'details':{'format':'gguf','family':'qwen3'},'digest':digest}
        http.return_value={'models':[good]};self.assertEqual(qwen.local_model_digest(tag),digest);http.assert_called_once_with('tags')
        for rows in ([good|{'remote_host':'example.invalid'}],[good|{'digest':'not-a-hash'}],[good,good],[good|{'details':{'format':'gguf','family':'other'}}],[]):
            http.return_value={'models':rows}
            with self.assertRaises(ValueError):qwen.local_model_digest(tag)
    def test_compact_uses_real_context_limits_not_policy_change(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);(root/'main.py').write_text('MARKER = 42\n',encoding='utf-8');(root/'docs.md').write_text('MARKER explanation\n',encoding='utf-8');(root/'notes.md').write_text('MARKER unrelated\n',encoding='utf-8')
            baseline=specialists.run_specialist(root,'MARKER','qwen3:8b','reader')
            compact=specialists.run_specialist(root,'MARKER','qwen3:8b','reader',variant='compact')
            self.assertEqual(baseline['profile_variant'],'baseline');self.assertEqual(compact['profile_variant'],'compact')
            self.assertEqual(baseline['context']['budget']['max_chars'],3000);self.assertEqual(compact['context']['budget']['max_chars'],2000)
            self.assertEqual(compact['context']['budget']['limit'],2);self.assertEqual(compact['notes'][0]['text'],baseline['notes'][0]['text'])
            self.assertEqual(compact['input_tokens'],0);self.assertEqual(compact['output_tokens'],0)
            with self.assertRaises(ValueError):specialists.run_specialist(root,'MARKER','qwen3:8b','reader',variant='disable_checks')
    def test_policy_digest_pin_fails_closed(self):
        digest=specialists.profile_policy_digest();self.assertEqual(len(digest),64)
        with patch.object(specialists,'_policy_source_digest',return_value='b'*64):
            with self.assertRaises(ValueError):specialists.profile_policy_digest()
if __name__=='__main__':unittest.main()
