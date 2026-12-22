"""Bound embedding re-ranks only the pre-filtered local sources."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from studio import embedding_context as em

class EmbeddingTests(unittest.TestCase):
 def test_valid_rank(self):
  self.assertEqual(em._rank({'model':em.MODEL,'embeddings':[[1.,0.],[0,1],[1,0]]},2),[{'id':2,'score':1.0},{'id':1,'score':0.0}])
  for vectors in ([[1],[0]],[[1],[1,2]],[[1],[float('nan')]],[[1],[True]]):
   with self.assertRaises(ValueError):em._rank({'embeddings':vectors},1)
 @patch('studio.embedding_context.available',return_value=True)
 @patch('studio.qwen._ollama',return_value={'capabilities':['embedding']})
 @patch('studio.embedding_context._embed')
 def test_bounded_context_and_stale(self,embed,show,avail):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td).resolve();p=root/'code.py';p.write_text('def apple_total():\n    return 17\n',encoding='utf-8');(root/'.env').write_text('apple_total=PRIVATE_MARKER',encoding='utf-8')
   embed.return_value={'model':em.MODEL,'embeddings':[[1,0],[1,1]],'prompt_eval_count':12}
   result=em.rerank(root,'apple_total');self.assertEqual(result['input_tokens'],12);self.assertEqual(result['output_tokens'],0);self.assertTrue(em.verify_rerank(root,result));self.assertNotIn('PRIVATE_MARKER',str(embed.call_args))
   p.write_text('def apple_total():\n    return 18\n',encoding='utf-8');self.assertFalse(em.verify_rerank(root,result))
 @patch('studio.embedding_context._embed')
 def test_unknown_model_rejected(self,embed):
  with self.assertRaises(ValueError):em.rerank(Path.cwd(),'hello','other:cloud')
  embed.assert_not_called()
if __name__=='__main__':unittest.main()
