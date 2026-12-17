"""Derive a failing migration fixture from a complete unsigned candidate.

Never modifies the original candidate or any installed release. The normal
builder must already have qualified its SBOM and package closure. Only the
test-only signing pipeline accepts this separately named variant.
"""
import argparse
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
import shutil
import tempfile

from qualification_artifacts import identity, VERSIONS, digest

ROOT=Path(__file__).resolve().parents[2]
REVISION="native_qual_failure_01"
FILE=REVISION+".py"


def module(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    m=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def append_failure(release,head):
    import re
    if not isinstance(head,str) or not re.fullmatch(r"[a-zA-Z0-9_]{1,32}",head) or head==REVISION:
        raise ValueError("unexpected migration head")
    target=release/"alembic/versions"/FILE
    with target.open("x",encoding="utf-8") as stream:
        stream.write(f"""# Disposable qualification failure, never a production migration.
revision = {REVISION!r}
down_revision = {head!r}
branch_labels = None
depends_on = None

def upgrade():
    raise RuntimeError("NATIVE_QUALIFICATION_INTENTIONAL_MIGRATION_FAILURE")

def downgrade():
    raise RuntimeError("Qualification fixture cannot be downgraded")
""")
    return target


def migration_heads(release):
    """Load the verified artifact graph with its own application imports.

    The installed runtime interpreter supplies dependencies. Isolated mode
    excludes checkout/PYTHONPATH and a fresh process avoids cached app
    modules from the caller or prior candidate. Never write bytecode into
    the verified inventory.
    """
    release=release.resolve(strict=True)
    script=(
        "import json,sys;from pathlib import Path;"
        "root=Path(sys.argv[1]);sys.path.insert(0,str(root));"
        "from alembic.script import ScriptDirectory;"
        "print(json.dumps(ScriptDirectory(str(root/'alembic')).get_heads()))"
    )
    result=subprocess.run([sys.executable,"-I","-B","-c",script,str(release)],
                          cwd=release,check=True,capture_output=True,text=True,timeout=60)
    heads=json.loads(result.stdout)
    if not isinstance(heads,list) or any(not isinstance(x,str) for x in heads):
        raise ValueError("unexpected migration graph evidence")
    return heads


def derive(unsigned,output):
    identity()
    if output.exists():
        raise FileExistsError("fault output already exists")
    builder=module("fault_bundle_builder",ROOT/"scripts/native-install/build/build-native-bundle.py")
    verifier=module("fault_bundle_verifier",ROOT/"scripts/native-install/lib/verify-bundle.py")
    version=VERSIONS[1]
    name=f"datarelay-control-native-{version}-noble-amd64.tar.gz"
    source=unsigned/version/name
    builder.verify_checksum(source,source.with_name(name+".sha256"))
    with tempfile.TemporaryDirectory(prefix="native-fault-",dir=output.parent) as tmp:
        payload=Path(tmp)/"payload"
        payload.mkdir()
        verifier.extract_archive(source,payload)
        verifier.verify_inventory(payload)
        release=payload/"release"
        verifier.verify_inventory(release)
        heads=migration_heads(release)
        if len(heads)!=1:
            raise ValueError("expected one source migration head")
        append_failure(release,heads[0])
        if migration_heads(release)!=[REVISION]:
            raise ValueError("fault fixture graph differs")
        builder.checksums(release)
        builder.checksums(payload)
        verifier.verify_inventory(release)
        verifier.verify_inventory(payload)
        staged=Path(tmp)/"result"
        staged.mkdir()
        shutil.copytree(unsigned/VERSIONS[0],staged/VERSIONS[0])
        (staged/version).mkdir()
        artifact=staged/version/name
        builder.write_archive(payload,artifact)
        (artifact.with_name(name+".sha256")).write_text(f"{digest(artifact)}  {name}\n")
        staged.rename(output)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("unsigned",type=Path)
    p.add_argument("output",type=Path)
    args=p.parse_args()
    derive(args.unsigned,args.output)
