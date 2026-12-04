"""Docker-only regression for clean PostgreSQL shutdown and custom-role restarts."""
import argparse
import json
import subprocess
import time
import uuid
from pathlib import Path

def command(*args, check=True):
    result = subprocess.run(["docker", *args], text=True, capture_output=True, timeout=120)
    if check and result.returncode:
        raise RuntimeError(result.stdout + result.stderr)
    return (result.stdout + result.stderr if args[0] == "logs" else result.stdout).strip()

def check_role(image, custom):
    suffix = uuid.uuid4().hex[:10]
    name, volume = "pivot-lifecycle-" + suffix, "pivot-lifecycle-data-" + suffix
    role = "appdb" if custom else "postgres"
    password = "local-lifecycle-only"
    env = ["-e", "POSTGRES_USER=" + role, "-e", "POSTGRES_PASSWORD=" + password]
    for key, database in [("DATABASE_URL", "employ"), ("CANDIDATE_TEST_DATABASE_URL", "postgres"),
                          ("EMPLOYER_TEST_DATABASE_URL", "postgres")]:
        env += ["-e", key + "=postgresql+psycopg://" + role + ":" + password + "@127.0.0.1:5432/" + database]
    def create():
        command("run", "-d", "--stop-timeout", "10", "--name", name, "--mount",
                "type=volume,source=" + volume + ",target=/var/lib/postgresql/data", *env, image)
    def ready():
        for _ in range(90):
            if command("inspect", "-f", "{{.State.Running}}", name) != "true":
                raise AssertionError(command("logs", name))
            result = subprocess.run(["docker", "exec", name, "curl", "-s", "-o", "/dev/null",
                                     "-w", "%{http_code}", "http://127.0.0.1/api/users/me"],
                                    text=True, capture_output=True, timeout=5)
            if result.stdout == "401":
                return
            time.sleep(1)
        raise AssertionError("Container did not become ready")
    def sql(statement):
        return command("exec", "-e", "PGPASSWORD=" + password, name, "psql",
                       "-h", "127.0.0.1", "-U", role, "-d", "employ", "-tAc", statement)
    def clean_log():
        log = command("exec", name, "cat", "/var/log/csc4801/postgres.log")
        assert "database system was not properly shut down" not in log, log
        assert "automatic recovery in progress" not in log, log
    result = {"role": role, "container": name, "volume": volume}
    try:
        command("volume", "create", volume)
        create()
        ready()
        command("exec", "-w", "/app/backend", name, "python", "scripts/seed_demo.py")
        sql("CREATE TABLE lifecycle_probe (value text PRIMARY KEY); INSERT INTO lifecycle_probe VALUES ('preserved')")
        stopped_at = time.monotonic()
        command("stop", name)
        result["stop_seconds"] = round(time.monotonic() - stopped_at, 2)
        result["stop_exit_code"] = int(command("inspect", "-f", "{{.State.ExitCode}}", name))
        command("start", name)
        ready()
        assert sql("SELECT value FROM lifecycle_probe") == "preserved"
        clean_log()
        command("stop", name)
        command("rm", name)
        create()
        ready()
        assert sql("SELECT value FROM lifecycle_probe") == "preserved"
        clean_log()
        assert result["stop_exit_code"] == 0, result
        result.update(passed=True, same_container_restart=True, recreated_on_same_volume=True,
                      persisted_marker=True, crash_recovery=False)
    except Exception as error:
        result.update(passed=False, error=str(error))
    finally:
        command("rm", "-f", name, check=False)
        command("volume", "rm", volume, check=False)
    return result

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", required=True)
    parser.add_argument("--out")
    args = parser.parse_args()
    results = [check_role(args.image, custom) for custom in [False, True]]
    output = json.dumps(results, indent=2)
    print(output)
    if args.out:
        Path(args.out).write_text(output, encoding="utf-8")
    return 0 if all(row["passed"] for row in results) else 1

if __name__ == "__main__":
    raise SystemExit(main())
