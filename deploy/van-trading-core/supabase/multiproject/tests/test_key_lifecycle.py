"""Synthetic private-input tests; never read or issue live credentials."""
import base64
from contextlib import redirect_stdout
import copy
import hmac
import io
import json
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

BASE=pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0,str(BASE/'tools'))
import bootstrap as b
import key_lifecycle as k
import shared_storage as st

NOW=1796200000
DAY=86400


class KeyLifecycleContracts(unittest.TestCase):
    def setUp(self):
        self.projects=b.render.validate(json.loads((BASE/'projects.rehearsal.json').read_text()))
        self.p=self.projects[0]
        self.signer='synthetic-fixture-only-'+'x'*64
        self.old=self.credentials(self.p,self.signer,NOW-20*DAY)
        self.new={**self.old,'service_role_key':b.token(self.p,self.signer,'service_role',now=NOW-1)}
        clock=patch('time.time',return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def credentials(self,p,signer,now):
        return {'project_uuid':p['project_uuid'],'jwt_secret':signer,
                'anon_key':b.token(p,signer,'anon',now=now,public_anon_days=365),
                'service_role_key':b.token(p,signer,'service_role',now=now)}

    def verify(self,previous=None,replacement=None,**budgets):
        return k.verify_service_renewal(
            self.p,self.old if previous is None else previous,
            self.new if replacement is None else replacement,
            **({'minimum_old_remaining_seconds':DAY,'minimum_new_remaining_seconds':7*DAY}|budgets))

    def rewrite_claims(self,token,**claims):
        header,payload,_=token.split('.')
        row=json.loads(base64.urlsafe_b64decode(payload+'='*(-len(payload)%4)))
        row.update(claims)
        data=base64.urlsafe_b64encode(json.dumps(row,separators=(',',':')).encode()).decode().rstrip('=')
        body=header+'.'+data
        sig=base64.urlsafe_b64encode(hmac.digest(self.signer.encode(),body.encode(),'sha256')).decode().rstrip('=')
        return body+'.'+sig

    def test_renewal_preserves_public_key_and_signer_without_claiming_activation(self):
        result=self.verify()
        self.assertEqual(result['project_uuid'],self.p['project_uuid'])
        self.assertEqual(result['previous_service_remaining_seconds'],10*DAY)
        self.assertEqual(result['replacement_service_remaining_seconds'],30*DAY-1)
        self.assertTrue(result['public_key_preserved'])
        self.assertTrue(result['signer_preserved'])
        self.assertTrue(result['coordinated_activation_required'])
        self.assertFalse(result['online_rotation_qualified'])
        self.assertFalse(result['production_deploy_authorized'])
        text=json.dumps(result)
        for c in (self.old,self.new):
            for field in ('jwt_secret','anon_key','service_role_key'):
                self.assertNotIn(c[field],text)

    def test_cross_project_and_changed_signer_refused(self):
        wrong=self.credentials(self.projects[1],self.signer,NOW-1)
        with self.assertRaises(ValueError):self.verify(replacement=wrong)
        changed=self.credentials(self.p,'different-synthetic-fixture-'+'y'*64,NOW-1)
        with self.assertRaisesRegex(ValueError,'SIGNER_CHANGED'):self.verify(replacement=changed)

    def test_changed_public_key_and_same_service_key_refused(self):
        changed={**self.new,'anon_key':b.token(self.p,self.signer,'anon',now=NOW-1,public_anon_days=365)}
        with self.assertRaisesRegex(ValueError,'PUBLIC_KEY_CHANGED'):self.verify(replacement=changed)
        with self.assertRaisesRegex(ValueError,'NOT_A_NEW_KEY'):self.verify(replacement=self.old)
        with self.assertRaisesRegex(ValueError,'NOT_FORWARD'):self.verify(previous=self.new,replacement=self.old)

    def test_invalid_budget_and_insufficient_runway(self):
        for value in (True,0,299,30*DAY+1,'3600'):
            with self.subTest(value=value),self.assertRaises(ValueError):
                self.verify(minimum_old_remaining_seconds=value)
        with self.assertRaisesRegex(ValueError,'INSUFFICIENT_OLD_RUNWAY'):
            self.verify(minimum_old_remaining_seconds=10*DAY+1)
        with self.assertRaisesRegex(ValueError,'INSUFFICIENT_NEW_RUNWAY'):
            self.verify(minimum_new_remaining_seconds=30*DAY)
        self.verify(minimum_old_remaining_seconds=10*DAY,minimum_new_remaining_seconds=30*DAY-1)

    def test_public_key_expiry_constrains_both_runway_windows(self):
        anon=b.token(self.p,self.signer,'anon',now=NOW-29*DAY)
        old={**self.old,'anon_key':anon}
        new={**self.new,'anon_key':anon}
        with self.assertRaisesRegex(ValueError,'INSUFFICIENT_NEW_RUNWAY'):
            self.verify(previous=old,replacement=new)

    def test_privileged_lifetime_not_extended_and_future_issuance_denied(self):
        long=self.rewrite_claims(self.new['service_role_key'],exp=NOW+31*DAY)
        with self.assertRaisesRegex(ValueError,'PRIVILEGED_LIFETIME_EXCEEDED'):
            self.verify(replacement={**self.new,'service_role_key':long})
        future=b.token(self.p,self.signer,'service_role',now=NOW+1)
        with self.assertRaisesRegex(ValueError,'LIFETIME_INVALID'):
            self.verify(replacement={**self.new,'service_role_key':future})

    def test_bad_dates_and_malformed_or_wrong_role_keys_rejected(self):
        for expiry in (float('inf'),float('nan'),NOW,10**350,True,'1800000000',None):
            bad=self.rewrite_claims(self.new['service_role_key'],exp=expiry)
            with self.subTest(expiry=str(expiry)[:25]),self.assertRaises(ValueError):
                st.validate_credential_keys(self.p,{**self.new,'service_role_key':bad})
        for claims in ({'iat':True},{'iat':None},{'iat':NOW+1},{'role':'anon'},
                       {'project_ref':self.projects[1]['project_uuid']}):
            bad=self.rewrite_claims(self.new['service_role_key'],**claims)
            with self.subTest(claims=claims),self.assertRaises(ValueError):
                self.verify(replacement={**self.new,'service_role_key':bad})

    def test_exact_credential_fields_and_identity_required(self):
        for c in ({**self.new,'unexpected':'x'},{**self.new,'project_uuid':self.projects[1]['project_uuid']}):
            with self.assertRaises(ValueError):self.verify(replacement=c)

    def test_cli_private_inputs_and_nonsecret_receipt(self):
        with tempfile.TemporaryDirectory() as td:
            p=pathlib.Path(td)
            manifest=p/'manifest.json'
            manifest.write_text((BASE/'projects.rehearsal.json').read_text())
            old,new=p/'previous.json',p/'replacement.json'
            for file,data in ((old,self.old),(new,self.new)):
                file.write_text(json.dumps(data))
                file.chmod(0o600)
            out=p/'receipt'
            args=['--manifest',str(manifest),'--project',self.p['slug'],
                  '--previous',str(old),'--replacement',str(new),
                  '--minimum-old-remaining-seconds',str(DAY),
                  '--minimum-new-remaining-seconds',str(7*DAY),'--out',str(out)]
            stream=io.StringIO()
            with redirect_stdout(stream):self.assertEqual(k.main(args),0)
            self.assertIn('VERIFIED_NOT_DEPLOYED',stream.getvalue())
            receipt=out/'service-key-renewal-candidate.json'
            self.assertEqual(receipt.stat().st_mode&0o777,0o600)
            for secret in (self.signer,self.old['anon_key'],self.old['service_role_key'],self.new['service_role_key']):
                self.assertNotIn(secret,receipt.read_text()+stream.getvalue())
            with redirect_stdout(io.StringIO()):self.assertEqual(k.main(args),2)
            new.chmod(0o644)
            args[-1]=str(p/'rejected')
            with redirect_stdout(io.StringIO()):self.assertEqual(k.main(args),2)
            self.assertFalse((p/'rejected').exists())


if __name__=='__main__':
    unittest.main()
