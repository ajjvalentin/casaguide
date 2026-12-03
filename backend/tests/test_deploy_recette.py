"""`deploy.sh` appelle la recette en fin de course (OPS-8) — exécuté pour de vrai
dans un BAC À SABLE : dépôt git local (origine nue), faux psql/pip/sudo/systemctl/
curl dans le PATH, `CASAGUIDE_APP_DIR` vers un dossier temporaire. Aucun service,
aucune base, aucun réseau.

Vérifie : la recette tourne APRÈS le healthcheck ; son anomalie ou son échec ne
change pas le code de sortie du déploiement (fait) et ne le masque pas (la dernière
ligne dit « déploiement OK — version … » et l'état de la recette) ; un déploiement
en échec ne lance pas de recette et reste en échec.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.skipif(not shutil.which("git"), reason="git absent")

FAKES = {
    "psql": "#!/bin/sh\nexit 0\n",
    "systemctl": "#!/bin/sh\necho \"systemctl $*\" >> \"$FAKE_LOG\"\nexit 0\n",
    "journalctl": "#!/bin/sh\nexit 0\n",
    # sudo -n true → refus (sudoers restreint, comme en prod) ; sinon exécute.
    "sudo": "#!/bin/sh\nif [ \"$1\" = -n ]; then shift; [ \"$1\" = true ] && exit 1; fi\n"
            "exec \"$@\"\n",
    "curl": "#!/bin/sh\nprintf '%s' \"${FAKE_HTTP_CODE:-200}\"\n",
}
RECETTE = ("#!/bin/sh\necho \"RAPPORT-RECETTE\"\necho \"recette\" >> \"$FAKE_LOG\"\n"
           "exit \"${FAKE_RECETTE_RC:-0}\"\n")


def _exe(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
                   cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def sandbox(tmp_path):
    seed = tmp_path / "seed"
    (seed / "db" / "migrations").mkdir(parents=True)
    (seed / "db" / "migrations" / "001_a.sql").write_text("SELECT 1;\n")
    (seed / "db" / "migrations" / "002_b.sql").write_text("SELECT 1;\n")
    (seed / "db" / "seed.sql").write_text("SELECT 1;\n")
    (seed / "backend").mkdir()
    (seed / "backend" / "requirements.txt").write_text("\n")
    (seed / "ops").mkdir()
    (seed / "ops" / "requirements.txt").write_text("\n")
    _exe(seed / "ops" / "recette.sh", RECETTE)
    _git(seed, "init", "-q", "-b", "main")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "bac à sable")
    origin = tmp_path / "origin.git"
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(origin))
    app = tmp_path / "app"
    _git(tmp_path, "clone", "-q", str(origin), str(app))
    _exe(app / ".venv" / "bin" / "pip", "#!/bin/sh\nexit 0\n")
    bindir = tmp_path / "bin"
    for name, body in FAKES.items():
        _exe(bindir / name, body)
    log = tmp_path / "calls.log"
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}",
           "CASAGUIDE_APP_DIR": str(app), "FAKE_LOG": str(log)}

    def run(**extra):
        r = subprocess.run(["bash", str(ROOT / "deploy.sh")], env={**env, **extra},
                           capture_output=True, text=True, timeout=120)
        calls = log.read_text().splitlines() if log.exists() else []
        return r, calls
    return run, app


def _last_line(r) -> str:
    return [l for l in (r.stdout + r.stderr).splitlines() if l.strip()][-1]


def test_recette_runs_after_a_successful_deploy(sandbox):
    run, app = sandbox
    r, calls = run()
    assert r.returncode == 0, r.stdout + r.stderr
    out = r.stdout
    assert out.index("healthcheck") < out.index("RAPPORT-RECETTE")
    assert calls.index("systemctl restart casaguide") < calls.index("recette")
    assert "déploiement OK" in _last_line(r) and "rien à signaler" in _last_line(r)
    state = json.loads((app / "backend" / "var" / "ops" / "deploy.json").read_text())
    assert state["migrations"] == 2


@pytest.mark.parametrize("rc,word", [("1", "anomalie"), ("2", "RECETTE EN ÉCHEC")])
def test_recette_failure_is_visible_but_does_not_undo_the_deploy(sandbox, rc, word):
    run, _ = sandbox
    r, calls = run(FAKE_RECETTE_RC=rc)
    assert r.returncode == 0                       # le déploiement est fait
    assert "RAPPORT-RECETTE" in r.stdout
    last = _last_line(r)
    assert "déploiement OK" in last and word in last


def test_failed_deploy_stays_failed_and_runs_no_recette(sandbox):
    run, _ = sandbox
    r, calls = run(FAKE_HTTP_CODE="503")
    assert r.returncode != 0
    assert "healthcheck /health échoué" in r.stderr
    assert "recette" not in calls and "RAPPORT-RECETTE" not in r.stdout


def test_deploy_sh_calls_recette_last():
    src = (ROOT / "deploy.sh").read_text(encoding="utf-8")
    assert src.rindex("ops/recette.sh") > src.index("sync_systemd_units\n")
    assert '"$APP_DIR/ops/recette.sh" || recette_rc=$?' in src


def test_without_sudo_the_exact_unit_commands_are_printed(sandbox):
    """Sudoers restreint (prod) : deploy.sh n'installe rien lui-même et imprime les
    commandes EXACTES pour les seules unités modifiées."""
    run, app = sandbox
    (app / "ops" / "casaguide-backup.service").write_text("[Service]\n")
    r, _ = run()
    assert r.returncode == 0
    err = r.stderr
    assert f"sudo cp {app}/ops/casaguide-backup.service /etc/systemd/system/" in err
    assert "sudo systemctl daemon-reload" in err
    assert "enable --now" not in err          # aucun timer modifié → rien à activer
