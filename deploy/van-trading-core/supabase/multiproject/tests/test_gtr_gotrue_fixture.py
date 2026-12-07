"""Local source-level regression of the actual native fixture's bindings."""
import json
from pathlib import Path
import unittest
from rehearse_gtr_gotrue_hook import exact_projects, validate_hook, SQL, g
from rehearse_native import render

BASE=Path(__file__).resolve().parents[1]

class GTRFixtureSource(unittest.TestCase):
    def projects(self):
        return render.validate(json.loads((BASE/'projects.rehearsal.json').read_text()))
    def test_real_sorted_manifest(self):
        old=self.projects()
        self.assertEqual([p['slug'] for p in old],['fixture-project','nissan-gtr'])
        new=exact_projects(old)
        self.assertEqual(new,[old[0],g.PROJECT])
        self.assertNotEqual(old[1]['hostname'],new[1]['hostname'])
    def test_reversed_order(self):
        old=list(reversed(self.projects()))
        self.assertEqual(exact_projects(old),[g.PROJECT,old[1]])
    def test_duplicate_rejected(self):
        old=self.projects()
        with self.assertRaises(ValueError):exact_projects([old[1],old[1]])
    def test_shared_identity_rejected(self):
        old=self.projects()
        old[0]['database']=g.PROJECT['database']
        with self.assertRaises(ValueError):exact_projects(old)
    def test_exact_hook(self):
        self.assertIn('CREATE FUNCTION public.hook_before_user_created',validate_hook(SQL.read_bytes()))
    def test_mutated_hook(self):
        with self.assertRaises(ValueError):validate_hook(SQL.read_bytes()+b'changed')

if __name__=='__main__':unittest.main()
