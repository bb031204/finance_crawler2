import json,tempfile,unittest
from pathlib import Path
from finance_agent.core import dump
from resume_crawler import prepare_new_configuration


class NewConfigurationTests(unittest.TestCase):
    def test_paused_control_is_archived_without_touching_queue(self):
        with tempfile.TemporaryDirectory() as name:
            root=Path(name).resolve();old={'status':'paused','config_hash':'old','progress':{'seen':['one']}}
            dump(root/'.runtime/control/run.json',old);dump(root/'.runtime/control/pause.json',{'requested':True})
            dump(root/'.runtime/simple/state.json',{'pending':['two']})
            before=(root/'.runtime/simple/state.json').read_bytes()
            archive=prepare_new_configuration(root)
            self.assertEqual(json.loads((archive/'run.json').read_text()),old)
            self.assertEqual((root/'.runtime/simple/state.json').read_bytes(),before)
            self.assertFalse((root/'.runtime/control/pause.json').exists())

    def test_running_control_is_not_overridden(self):
        with tempfile.TemporaryDirectory() as name:
            root=Path(name).resolve();dump(root/'.runtime/control/run.json',{'status':'running'})
            with self.assertRaises(ValueError):prepare_new_configuration(root)
            self.assertEqual(json.loads((root/'.runtime/control/run.json').read_text())['status'],'running')


if __name__=='__main__':unittest.main(verbosity=2)
