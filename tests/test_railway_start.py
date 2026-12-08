"""The Railway launcher runs the API and the worker together and dies if either dies."""
import sys
import time

from deploy.railway_start import commands, run


def test_commands_use_railway_port():
    api, worker = commands({"PORT": "4321"})
    assert api[-2:] == ["--port", "4321"] and "0.0.0.0" in api
    assert worker[-1] == "start" and "insurenow.worker" in worker


def test_commands_default_port():
    assert commands({})[0][-1] == "8000"


def test_exits_nonzero_when_one_process_dies_and_stops_the_other():
    short = [sys.executable, "-c", "import sys; sys.exit(3)"]
    long = [sys.executable, "-c", "import time; time.sleep(30)"]
    t0 = time.monotonic()
    code = run([long, short], poll_s=0.05, grace_s=2)
    assert code == 3 and time.monotonic() - t0 < 10


def test_clean_exit_of_one_process_is_still_a_failure():
    done = [sys.executable, "-c", "pass"]
    long = [sys.executable, "-c", "import time; time.sleep(30)"]
    assert run([done, long], poll_s=0.05, grace_s=2) != 0


def test_db_goes_on_the_railway_volume_even_if_db_path_is_relative():
    from deploy.railway_start import child_env
    env = child_env({"RAILWAY_VOLUME_MOUNT_PATH": "/data", "DB_PATH": "insurenow.db"})
    assert env["DB_PATH"] == "/data/insurenow.db"


def test_db_path_already_on_the_volume_is_kept():
    from deploy.railway_start import child_env
    env = child_env({"RAILWAY_VOLUME_MOUNT_PATH": "/data", "DB_PATH": "/data/sub/claims.db"})
    assert env["DB_PATH"] == "/data/sub/claims.db"


def test_without_a_volume_db_path_is_untouched():
    from deploy.railway_start import child_env
    assert child_env({"DB_PATH": "x.db"})["DB_PATH"] == "x.db"
    assert "DB_PATH" not in child_env({})
