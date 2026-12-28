import hashlib
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
import unittest
from deploy.install import verified_files

ROOT=Path(__file__).resolve().parents[1]

class PackageTests(unittest.TestCase):
    def test_reproducible_bundle_exact_checksum(self):
        with tempfile.TemporaryDirectory() as a,tempfile.TemporaryDirectory() as b:
            subprocess.run([sys.executable,str(ROOT/"deploy"/"package.py"),a],check=True,capture_output=True)
            subprocess.run([sys.executable,str(ROOT/"deploy"/"package.py"),b],check=True,capture_output=True)
            left=next(Path(a).glob("*.tar.gz"))
            right=next(Path(b).glob("*.tar.gz"))
            self.assertEqual(left.read_bytes(),right.read_bytes())
            manifest=json.loads((Path(a)/"mvartwork-manifest.json").read_text())
            self.assertEqual(manifest["sha256"],hashlib.sha256(left.read_bytes()).hexdigest())
            self.assertEqual(manifest["version"],"0.3.2")
            self.assertTrue(manifest["release"])
            self.assertEqual(left.name,"mvartwork-0.3.2.tar.gz")
            self.assertEqual(len(verified_files(left,manifest["sha256"])),6)
            with tarfile.open(left) as archive:
                self.assertEqual(archive.extractfile("README.md").read(),
                                 (ROOT/"README.md").read_bytes())
            with self.assertRaisesRegex(ValueError,"SHA256 mismatch"):
                verified_files(left,"0"*64)

    def test_debian_manifest_extension_retains_native_checksum(self):
        with tempfile.TemporaryDirectory() as tmp:
            out=Path(tmp)
            pack=ROOT/"deploy"/"package.py"
            subprocess.run([sys.executable,str(pack),str(out)],check=True,capture_output=True)
            native=json.loads((out/"mvartwork-manifest.json").read_text())
            archive=out/native["file"]
            subprocess.run([sys.executable,str(ROOT/"deploy"/"debian"/"build_deb.py"),
                            "--version","0.3.2","--api-min","0.3.2","--archive",str(archive),
                            "--sha256",native["sha256"],"--output",str(out)],check=True,capture_output=True)
            deb=out/"mvartwork_0.3.2_all.deb"
            subprocess.run([sys.executable,str(pack),str(out),"--deb",str(deb)],check=True,capture_output=True)
            extended=json.loads((out/"mvartwork-manifest.json").read_text())
            self.assertEqual({k:v for k,v in extended.items() if k!="debian"},native)
            self.assertEqual(extended["debian"],dict(file=deb.name,
                sha256=hashlib.sha256(deb.read_bytes()).hexdigest(),size=deb.stat().st_size,architecture="all"))
            bad=out/"wrong.deb"
            bad.write_bytes(deb.read_bytes())
            self.assertNotEqual(subprocess.run([sys.executable,str(pack),str(out),"--deb",str(bad)],
                capture_output=True).returncode,0)

if __name__=="__main__": unittest.main()
