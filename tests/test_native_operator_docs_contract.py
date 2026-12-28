"""Check operator documentation against the actual public candidate CLI.

No host effects, credentials or signed production artifact are used.
The hosted lifecycle qualification remains a separate execution gate.
"""
import re
import shlex
import subprocess
from pathlib import Path
import sys
import importlib.util

import pytest

ROOT=Path(__file__).resolve().parents[1]
LIB=ROOT/"scripts/native-install/lib"
sys.path.insert(0,str(LIB))
GUIDES=("native-install-guide.md","native-upgrade-rollback.md","native-backup-restore.md",
        "native-offline-install.md","native-nginx.md")
VALUES={"BUNDLE":"/missing-fixture/bundle","ORIGINAL_BUNDLE":"/missing-fixture/original",
        "ACTIVE_BUNDLE":"/missing-fixture/active","TARGET_BUNDLE":"/missing-fixture/target",
        "TRUSTED_KEY":"/missing-fixture/key","PUBLISHER_PIN":"a"*64,"PUBLISHER":"fixture",
        "DATABASE_URL_FILE":"/missing-fixture/db","RECEIPT_SHA256":"b"*64,
        "ARCHIVE":"/missing-fixture/archive.tar.gz","MANIFEST":"/missing-fixture/manifest.json",
        "SIGNATURE":"/missing-fixture/manifest.json.sig","STAGING":"/missing-fixture/staging"}


def commands():
    for name in GUIDES:
        text=(ROOT/"docs/deployment"/name).read_text()
        for command in re.findall(r"^```bash native-e2e\n(.*?)\n```$",text,re.M|re.S):
            assert "\n" not in command
            args=shlex.split(command)
            if args[0]=="sudo": args.pop(0)
            assert args[0]=="bash"
            yield name,[VALUES[a[1:]] if a.startswith("$") else a for a in args]


def load_operator():
    spec=importlib.util.spec_from_file_location("docs_operator",LIB/"operator-cli.py")
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("name,argv",list(commands()))
def test_documented_public_command(name,argv,monkeypatch,tmp_path):
    argv=[str(tmp_path/"missing"/Path(a).name) if a.startswith("/missing-fixture/") else a for a in argv]
    script=argv[1]
    assert script in {"scripts/native-install/preflight.sh","scripts/native-install/install.sh",
                      "scripts/native-install/operator.sh","scripts/native-install/verify-native-bundle.sh"}
    # Test each documented command's argument contract, never evaluate
    # Markdown as shell code or access an installed product.
    if script.endswith("preflight.sh"):
        assert len(argv)==2
        return
    if script.endswith("operator.sh"):
        module=load_operator()
        args=module.parser().parse_args(argv[2:])
        module.validate_options(module.parser(),args)
        assert args.operation in module.READ_OPERATIONS
        # Exercise real public dispatcher, fail closed at the exact
        # signed bundle boundary before any backend construction.
        monkeypatch.setattr(module.os,"geteuid",lambda:0)
        with pytest.raises(SystemExit) as exc:
            module.main(argv[2:])
        assert exc.value.code==4
    else:
        if script.endswith("install.sh"):
            assert "--dry-run" in argv
        result=subprocess.run(argv,cwd=ROOT,capture_output=True,text=True,timeout=15)
        assert result.returncode==4, result.stderr


def test_native_docs_inventory_and_qualification_boundary():
    index=(ROOT/"docs/README.md").read_text()
    for guide in GUIDES:
        text=(ROOT/"docs/deployment"/guide).read_text()
        assert "./deployment/"+guide in index
        assert "qualification candidate" in text
        assert "effect_contract" not in text and "ignoreHTTPSErrors" not in text
        for link in re.findall(r"\]\(([^)]+)\)",text):
            if not link.startswith(("http:","https:","#")):
                assert (ROOT/"docs/deployment"/link.split("#")[0]).exists(),link
    observed=[argv[2] for _,argv in commands() if argv[1].endswith("operator.sh")]
    assert set(observed)==set(load_operator().READ_OPERATIONS)
    assert "C-NATIVE-1–20" in (ROOT/"docs/architecture/source-of-truth-index.md").read_text()
