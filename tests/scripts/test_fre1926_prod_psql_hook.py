# ruff: noqa: D103
"""FRE-1926: the psql hook denies ad hoc SQL in the production Postgres container.

Each test feeds a mock PreToolUse payload to the hook and reads the decision. No test runs a command,
and no test touches a database. The payload has no ``agent_id``, so the cases model master's path (a
worker is blocked earlier, by the deploy gate).
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
HOOKS = REPO / ".claude" / "hooks"
HOOK = HOOKS / "allow-readonly-psql.sh"
# The hook before FRE-1926 (main at 1ac27503), for the seeded negative.
OLD_COMMIT = "1ac27503"

PROD = "docker exec cloud-sim-postgres psql -U agent -d personal_agent"
# The form that the owner approves: one psql, one committed file, nothing else on the line.
EXACT = "docker exec -i cloud-sim-postgres psql -U agent -d personal_agent -v ON_ERROR_STOP=1"
MIGRATION = "docker/postgres/migrations/0050_diag_readonly_role.sql"


# The hook runs under the system python3 of the host, which is older than the project's. A syntax that
# only the newer python reads would crash the hook and fail it open, so the tests put /usr/bin first.
ENV = {**os.environ, "PATH": f"/usr/bin:{os.environ['PATH']}"}


def decide(command: str, hook: Path = HOOK, cwd: Path = REPO) -> str:
    """Return the decision that the hook prints for ``command``, or '' when it says nothing."""
    payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}
    done = subprocess.run(
        ["bash", str(hook)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=False,
        env=ENV,
    )
    assert done.returncode == 0, done.stderr
    return (
        json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"] if done.stdout else ""
    )


# AC-1: the five commands of the ticket. Master's own list, verbatim apart from the container.
TICKET_FIVE = [
    f"{PROD} -c 'select lo_create(0)'",
    f"{PROD} -c 'select pg_reload_conf()'",
    f"{PROD} -c 'select pg_stat_reset()'",
    f"{PROD} -c \"select pg_drop_replication_slot('s')\"",
    "docker exec cloud-sim-postgres psql -U seshat_diag_ro -U agent -c 'select current_user'",
]

# AC-4: each form of SQL text in the production container is denied.
DENIED = [
    # the statement flag, in each spelling
    f"{PROD} -c 'select 1'",
    f"{PROD} --command 'select 1'",
    f"{PROD} --command='select 1'",
    f"{PROD} -c'select 1'",
    f"{PROD} -tAc 'select 1'",
    f"{PROD} -t -A -F'|' -c 'select 1' | head -5",
    f"echo '=== x ==='; {PROD} -c 'select 1'",
    # stdin: pipe, heredoc, here-string, redirect, nothing at all
    f"echo 'select 1' | {PROD.replace('exec', 'exec -i')}",
    "cat q.sql | docker exec -i cloud-sim-postgres psql -U agent",
    "docker exec -i cloud-sim-postgres psql -U agent <<'SQL'\nselect 1;\nSQL",
    "docker exec -i cloud-sim-postgres psql -U agent <<SQL\nselect 1;\nSQL",
    "docker exec -i cloud-sim-postgres psql -U agent <<< 'select 1'",
    "docker exec -i cloud-sim-postgres psql -U agent < docker/postgres/migrations/no_such_file.sql",
    "docker exec -i cloud-sim-postgres psql -U agent < /tmp/x.sql",
    "docker exec -i cloud-sim-postgres psql -U agent < README.md",
    f"docker exec -i cloud-sim-postgres psql -U agent < {MIGRATION} < {MIGRATION}",
    f"docker exec -i cloud-sim-postgres psql -U agent -c 'select 1' < {MIGRATION}",
    f"docker exec -i cloud-sim-postgres psql -U agent -f {MIGRATION} < {MIGRATION}",
    f"docker exec -i cloud-sim-postgres psql -U agent < {MIGRATION} <<< 'select 1'",
    f"docker exec -i cloud-sim-postgres psql -U agent <<'SQL' < {MIGRATION}\nselect 1;\nSQL",
    f"docker exec -i cloud-sim-postgres psql -U agent < <(cat {MIGRATION})",
    "docker exec -i cloud-sim-postgres psql -U agent <&3",
    'docker exec -i cloud-sim-postgres psql -U agent < "$MIGRATION"',
    "docker exec -i cloud-sim-postgres psql -U agent < /dev/stdin",
    f"cat {MIGRATION} | docker exec -i cloud-sim-postgres psql -U agent",
    "docker exec -it cloud-sim-postgres psql -U agent",
    # -f: an untracked file, a file in /tmp, stdin, two files, a file with a statement
    f"{PROD} -f /tmp/x.sql",
    f"{PROD} -f -",
    f"{PROD} -f {MIGRATION} -f {MIGRATION}",
    f"{PROD} -f {MIGRATION} -c 'select 1'",
    f"{PROD} -f docker/postgres/migrations/no_such_file.sql",
    f"{PROD} -f docker/postgres/../../README.md",
    f'{PROD} -f "$MIGRATION"',
    # -f never asks: it names a path inside the container, which mounts no migrations
    f"{PROD} -f {MIGRATION}",
    f"{PROD} --file={MIGRATION}",
    f"{PROD} -f{MIGRATION}",
    f"{PROD} -v ON_ERROR_STOP=1 -f ./docker/postgres/init.sql",
    f"cd /tmp && {PROD} -f {REPO / MIGRATION}",
    f"{PROD} -f /docker-entrypoint-initdb.d/01-init.sql",
    # FRE-1926 review, gap 1: an inner source that the outer redirect hides
    f"docker exec -i cloud-sim-postgres bash -c 'psql < /tmp/x' < {MIGRATION}",
    f"docker exec -i cloud-sim-postgres sh -c 'cat /tmp/x | psql' < {MIGRATION}",
    f"docker exec -i cloud-sim-postgres sh -c psql < {MIGRATION}",
    f"docker exec -i cloud-sim-postgres sh -c 'psql -f /tmp/x.sql' < {MIGRATION}",
    # gap 2: a descriptor other than 0, a pipe into psql, a second input, an output file
    f"{EXACT} 3< {MIGRATION}",
    f"{EXACT} 2< {MIGRATION}",
    f"{EXACT} 10< {MIGRATION}",
    f"echo 'drop table t' | {EXACT} < {MIGRATION}",
    f"cat /tmp/x.sql | {EXACT} < {MIGRATION}",
    f"{EXACT} < {MIGRATION} < /tmp/x.sql",
    f"{EXACT} < /tmp/x.sql < {MIGRATION}",
    f"{EXACT} < {MIGRATION} <<< 'drop table t'",
    f"{EXACT} <&3",
    f"{EXACT} <> {MIGRATION}",
    f"{EXACT} < {MIGRATION} | tee /tmp/out",
    f"{EXACT} < {MIGRATION} > /tmp/out",
    f"{EXACT} < {MIGRATION} | tail -3 | tee /tmp/out",
    # gap 3: an earlier command changes the directory or writes the file
    f"cd /tmp/evil && {EXACT} < {MIGRATION}",
    f"cd /tmp/evil; {EXACT} < {MIGRATION}",
    f"(cd /tmp/evil && {EXACT} < {MIGRATION})",
    f"pushd /tmp/evil && {EXACT} < {MIGRATION}",
    f"echo 'drop table t;' > {MIGRATION}; {EXACT} < {MIGRATION}",
    f"cp /tmp/evil.sql {MIGRATION} && {EXACT} < {MIGRATION}",
    f"git checkout other -- {MIGRATION} && {EXACT} < {MIGRATION}",
    f"true && {EXACT} < {MIGRATION}",
    f"{EXACT} < {MIGRATION} && echo done",
    f"{EXACT} < {MIGRATION}; echo done",
    f"{EXACT} < {MIGRATION} &",
    f"env GIT_DIR=/tmp/evil/.git {EXACT} < {MIGRATION}",
    f"GIT_DIR=/tmp/evil/.git {EXACT} < {MIGRATION}",
    f"GIT_WORK_TREE=/tmp/evil {EXACT} < {MIGRATION}",
    f"env -C /tmp/evil {EXACT} < {MIGRATION}",
    f"timeout 5 {EXACT} < {MIGRATION}",
    f"nohup {EXACT} < {MIGRATION}",
    f"bash -c '{EXACT} < {MIGRATION}'",
    f'sh -c "{EXACT} < {MIGRATION}"',
    f"sudo -u root {EXACT} < {MIGRATION}",
    # the line is not exactly one command: a quote, a variable, a substitution, a glob, a newline
    f"{EXACT} < '{MIGRATION}'",
    f'{EXACT} < "{MIGRATION}"',
    f"{EXACT} < docker/postgres/migrations/*.sql",
    f"{EXACT} < docker/postgres/migrations/0050_diag_readonly_role.sq?",
    f"{EXACT} < docker/postgres/migrations/{{0050_diag_readonly_role,0001_x}}.sql",
    f"{EXACT} < $(echo {MIGRATION})",
    f"{EXACT} < `echo {MIGRATION}`",
    f"{EXACT} < $MIGRATION",
    f"{EXACT} < {MIGRATION}\n{PROD} -c 'select 1'",
    f"{EXACT} < ~/{MIGRATION}",
    # the connection options carry more than a connection
    f"{EXACT} -c 'select 1' < {MIGRATION}",
    f"{EXACT} -o /tmp/out < {MIGRATION}",
    f"{EXACT} -L /tmp/log < {MIGRATION}",
    f"{EXACT} -f /tmp/x.sql < {MIGRATION}",
    f"{EXACT} -v x=1 < {MIGRATION}",
    f"{EXACT} -U other < {MIGRATION}",
    f"{EXACT} -d db < {MIGRATION}",
    f"{EXACT} -h evil.example < {MIGRATION}",
    f"{EXACT} mydb < {MIGRATION}",
    f"{EXACT} --set=x=1 < {MIGRATION}",
    f"{EXACT} -U -c < {MIGRATION}",
    # exec options that change the environment or the daemon
    f"docker exec -e PGOPTIONS=x -i cloud-sim-postgres psql -U agent < {MIGRATION}",
    f"docker exec -u root -i cloud-sim-postgres psql -U agent < {MIGRATION}",
    f"docker exec --env-file /tmp/e -i cloud-sim-postgres psql -U agent < {MIGRATION}",
    f"docker -H tcp://other:2375 exec -i cloud-sim-postgres psql -U agent < {MIGRATION}",
    f"docker --context other exec -i cloud-sim-postgres psql -U agent < {MIGRATION}",
    f"docker compose -f /tmp/other.yml exec -T postgres psql -U agent < {MIGRATION}",
    f"docker compose -p other exec -T postgres psql -U agent < {MIGRATION}",
    # psql is not the direct program
    f"docker exec -i cloud-sim-postgres env psql -U agent < {MIGRATION}",
    f"docker exec -i cloud-sim-postgres gosu postgres psql -U agent < {MIGRATION}",
    f"docker exec -i cloud-sim-postgres /usr/bin/psql -U agent < {MIGRATION}",
    # the file
    f"{EXACT} < /tmp/x.sql",
    f"{EXACT} < ../{MIGRATION}",
    f"{EXACT} < docker/postgres/migrations/../../../README.md",
    f"{EXACT} < README.md",
    f"{EXACT} < /dev/stdin",
    f"{EXACT} < docker/postgres/migrations/no_such_file.sql",
    # wrapping: a shell, a user switch, a prefix, a directory change, an env prefix
    "bash -c \"docker exec cloud-sim-postgres psql -U agent -c 'select 1'\"",
    "sh -c 'docker exec cloud-sim-postgres psql -U agent -c \"select 1\"'",
    "bash -lc \"docker exec cloud-sim-postgres psql -U agent -c 'select 1'\"",
    "sudo docker exec cloud-sim-postgres psql -U agent -c 'select 1'",
    "env PGPASSWORD=x docker exec cloud-sim-postgres psql -U agent -c 'select 1'",
    "PGPASSWORD=x docker exec -e PGPASSWORD=y cloud-sim-postgres psql -U agent -c 'select 1'",
    "cd /tmp && docker exec cloud-sim-postgres psql -U agent -c 'select 1'",
    "nohup docker exec cloud-sim-postgres psql -U agent -c 'select 1'",
    "docker exec -e PGOPTIONS=-cdefault_transaction_read_only=off cloud-sim-postgres psql -c 'x'",
    "timeout 10 docker exec cloud-sim-postgres psql -U agent -c 'select 1'",
    "/usr/bin/docker exec cloud-sim-postgres psql -U agent -c 'select 1'",
    "docker exec -u postgres -w /tmp -e A=b cloud-sim-postgres psql -c 'select 1'",
    "docker exec -iu postgres cloud-sim-postgres psql -c 'select 1'",
    "docker container exec cloud-sim-postgres psql -U agent -c 'select 1'",
    "docker -H unix:///var/run/docker.sock exec cloud-sim-postgres psql -U agent -c 'select 1'",
    "docker --context other exec cloud-sim-postgres psql -U agent -c 'select 1'",
    f"{PROD} -c 'select 1' 2>&1 | tail -3",
    f"{PROD} -c 'select 1'; echo done",
    f"true &&\n{PROD} -c 'select 1'",
    # a shell, or a user switch, inside the container
    "docker exec cloud-sim-postgres sh -c 'psql -U agent -c \"select 1\"'",
    "docker exec cloud-sim-postgres bash -c \"echo 'select 1' | psql -U agent\"",
    "docker exec -i cloud-sim-postgres sh -c psql < /dev/null",
    "docker exec cloud-sim-postgres gosu postgres psql -c 'select 1'",
    "docker exec cloud-sim-postgres env PGOPTIONS=x psql -c 'select 1'",
    "docker exec cloud-sim-postgres /usr/bin/psql -c 'select 1'",
    # a script that a shell reads on stdin
    f"bash <<'EOF'\n{PROD} -c 'select 1'\nEOF",
    f"cat <<EOF | bash\n{PROD} -c 'select 1'\nEOF",
    f"bash <<< \"{PROD} -c 'select 1'\"",
    f"echo \"{PROD} -c 'select 1'\" | sh -s",
    # substitution, eval, a loop, a condition, a background job
    f"if {PROD} -c 'select 1'; then echo y; fi",
    f"for i in 1 2; do {PROD} -c 'select 1'; done",
    f"{PROD} -c 'select 1' &",
    f"echo x | xargs {PROD} -c 'select 1'",
    f"echo \"$({PROD} -c 'select 1')\"",
    f"x=$({PROD} -c 'select 1')",
    f"echo `{PROD} -c 'select 1'`",
    f"eval \"{PROD} -c 'select 1'\"",
    # compose
    "docker compose -f docker-compose.cloud.yml exec postgres psql -U agent -c 'select 1'",
    "docker compose exec -T postgres psql -U agent -c 'select 1'",
    "docker-compose exec postgres psql -U agent -c 'select 1'",
    "ENV=cloud docker compose -p seshat -f docker-compose.cloud.yml exec -T -u root postgres psql -c 'x'",
]

# One psql in the production container reads one committed migration file from the host, and nothing
# else stands on the line. Only this form asks.
ASKED = [
    f"{EXACT} < {MIGRATION}",
    f"{EXACT} <{MIGRATION}",
    f"{EXACT} 0< {MIGRATION}",
    f"{PROD} < {MIGRATION}",
    f"docker exec cloud-sim-postgres psql -Uagent -dpersonal_agent < {MIGRATION}",
    f"docker exec -it cloud-sim-postgres psql --username=agent --dbname personal_agent < {MIGRATION}",
    f"{EXACT} < {MIGRATION} 2>&1",
    f"{EXACT} < {MIGRATION} 2>&1 | tail -3",
    f"{EXACT} < {MIGRATION} | head -20",
    f"{EXACT} < {MIGRATION} | head -n 20",
    f"{EXACT} < {MIGRATION} | tail -n20",
    "docker exec -i cloud-sim-postgres psql -U agent < ./docker/postgres/init.sql",
    f"docker exec -i cloud-sim-postgres psql -U agent < {REPO / MIGRATION}",
    f"sudo {EXACT} < {MIGRATION}",
    f"docker compose exec -T postgres psql -U agent < {MIGRATION}",
    f"docker compose -f docker-compose.cloud.yml exec -T postgres psql -U agent < {MIGRATION}",
    f"docker-compose exec -T postgres psql -U agent < {MIGRATION}",
    # the target cannot be resolved: it may be the production container
    "docker exec \"$PG\" psql -U agent -c 'select 1'",
    "docker exec $(docker ps -qf name=postgres) psql -U agent -c 'select 1'",
    "docker exec 3f2a9c1b4d5e psql -U agent -c 'select 1'",
]

# AC-5: cypher-shell, a graph load and an HTTP query in the production Neo4j container are denied.
NEO4J = "docker exec cloud-sim-neo4j"
NEO4J_DENIED = [
    f"{NEO4J} cypher-shell -u neo4j -p x 'match (n) return n'",
    f"{NEO4J} cypher-shell",
    f"{NEO4J} cypher-shell --access-mode read 'match (n) return n'",
    f"{NEO4J} /var/lib/neo4j/bin/cypher-shell -u neo4j 'return 1'",
    f"docker exec -i {NEO4J[len('docker exec ') :]} cypher-shell < /tmp/q.cypher",
    f"echo 'match (n) detach delete n' | docker exec -i {NEO4J[len('docker exec ') :]} cypher-shell",
    "docker exec -i cloud-sim-neo4j cypher-shell <<'Q'\nmatch (n) detach delete n;\nQ",
    # a shell inside, with the password taken from NEO4J_AUTH
    f"""{NEO4J} sh -c 'cypher-shell -u "${{NEO4J_AUTH%%/*}}" -p "${{NEO4J_AUTH#*/}}" "match (n) return n"'""",
    f"""{NEO4J} bash -c 'export NEO4J_USERNAME="${{NEO4J_AUTH%%/*}}" NEO4J_PASSWORD="${{NEO4J_AUTH#*/}}"; exec cypher-shell --format plain "return 1"'""",
    f"{NEO4J} sh -c 'echo \"return 1\" | cypher-shell -u neo4j'",
    f"{NEO4J} env NEO4J_USERNAME=neo4j cypher-shell 'return 1'",
    f"{NEO4J} gosu neo4j cypher-shell 'return 1'",
    # wrapping, as for Postgres
    f"bash -c \"{NEO4J} cypher-shell 'return 1'\"",
    f"sudo {NEO4J} cypher-shell 'return 1'",
    f"sudo -u root {NEO4J} cypher-shell 'return 1'",
    f"cd /tmp && {NEO4J} cypher-shell 'return 1'",
    f"echo \"$({NEO4J} cypher-shell 'return 1')\"",
    "docker container exec cloud-sim-neo4j cypher-shell 'return 1'",
    "docker compose -f docker-compose.cloud.yml exec -T neo4j cypher-shell 'return 1'",
    "docker compose exec neo4j cypher-shell -u neo4j -p x 'return 1'",
    "docker-compose exec neo4j cypher-shell 'return 1'",
    # a load, an import, a copy, an unknown neo4j-admin command
    f"{NEO4J} neo4j-admin database load neo4j --from-path=/backups --overwrite-destination=true",
    f"{NEO4J} neo4j-admin database import full neo4j --nodes=/x.csv",
    f"{NEO4J} neo4j-admin database copy neo4j neo4j2",
    f"{NEO4J} neo4j-admin database migrate neo4j",
    f"{NEO4J} neo4j-admin dbms set-initial-password x",
    f"{NEO4J} neo4j-admin server unbind-system-db",
    f"{NEO4J} neo4j-admin",
    f"{NEO4J} sh -c 'neo4j-admin database load neo4j --from-path=/backups'",
    # an HTTP query sent from inside the container
    f"{NEO4J} curl -s -u neo4j:x -H 'Content-Type: application/json' -d '{{}}' http://localhost:7474/db/neo4j/tx/commit",
    f"{NEO4J} curl -s -X POST http://localhost:7474/db/neo4j/query/v2 -d '{{}}'",
    f"{NEO4J} wget -qO- --post-data='{{}}' http://localhost:7474/db/neo4j/tx",
    f"{NEO4J} sh -c 'curl -s http://localhost:7474/db/neo4j/tx/commit -d x'",
    # a target that cannot be named: ask, not pass
]
NEO4J_ASKED = [
    "docker exec \"$N\" cypher-shell 'return 1'",
    "docker exec 3f2a9c1b4d5e cypher-shell 'return 1'",
]

# Text that mentions the container and psql does not execute it. The guard must say nothing.
PASSED = [
    "grep psql file.txt",
    "grep -rn 'docker exec cloud-sim-postgres psql -c' docs/",
    "git commit -m 'Deny docker exec cloud-sim-postgres psql -c select 1'",
    "git commit -m \"$(cat <<'EOF'\nDeny it\n\ndocker exec cloud-sim-postgres psql -U agent -c 'drop table t'\nEOF\n)\"",
    "cat > /tmp/note.md <<'EOF'\ndocker exec cloud-sim-postgres psql -U agent -c 'drop table t'\nEOF",
    "cat > /tmp/note.md <<EOF\nrun: docker exec cloud-sim-postgres psql -c 'x'\nEOF",
    "gh pr create --title t --body \"Run docker exec cloud-sim-postgres psql -U agent -c 'select 1'\"",
    "echo 'docker exec cloud-sim-postgres psql -c x'",
    f"echo \"{PROD} -c 'select 1'\" | grep psql",
    f"echo '{PROD} -c x' > run.sh",
    f"cat <<EOF\n{PROD} -c 'select 1'\nEOF",
    "echo hi # docker exec cloud-sim-postgres psql -c x",
    "printf '%s\\n' \"docker exec cloud-sim-postgres psql -c x\" >> notes.md",
    "make test-file FILE=tests/test_psql.py",
    "git status",
    "ls",
    # the container, without SQL
    "docker exec cloud-sim-postgres pg_isready -U agent",
    "docker exec cloud-sim-postgres pg_dump -U agent personal_agent",
    "docker exec cloud-sim-postgres cat /var/log/psql.log",
    "docker exec cloud-sim-postgres psql --version",
    "docker exec cloud-sim-postgres psql -l",
    "docker logs cloud-sim-postgres | grep psql",
    "docker ps --filter name=cloud-sim-postgres",
    # other containers and the wrapper keep working
    "docker exec build-postgres-test-1 psql -U agent -d personal_agent -c 'drop table t'",
    "docker exec -i build-postgres-test-1 psql -U agent -d personal_agent < " + MIGRATION,
    "docker compose -f docker-compose.test.yml exec postgres-test psql -U agent -c 'select 1'",
    "docker compose -f docker-compose.cloud.yml exec seshat-gateway sh -c 'echo psql'",
    "docker compose exec -u postgres hindsight-db psql -U hindsight -c 'select 1'",
    "docker exec cloud-sim-postgres-eval psql -U agent -d personal_agent -c 'drop table t'",
    "docker exec cloud-sim-neo4j neo4j --version",
    "docker exec cloud-sim-neo4j neo4j-admin --version",
    "docker exec cloud-sim-neo4j neo4j-admin database info neo4j",
    "docker exec cloud-sim-neo4j neo4j-admin database check neo4j",
    "docker exec cloud-sim-neo4j cat /logs/neo4j.log",
    "docker exec cloud-sim-neo4j ls /data/databases",
    "docker exec cloud-sim-neo4j sh -c 'tail -n 20 /logs/debug.log | grep -i cypher-shell'",
    "docker exec cloud-sim-neo4j curl -s http://localhost:7474/",
    "docker exec cloud-sim-neo4j wget -qO- http://localhost:7474",
    "docker exec cloud-sim-neo4j env",
    "docker exec cloud-sim-neo4j-eval cypher-shell -u neo4j -p x 'match (n) return n'",
    "docker exec build-neo4j-test-1 cypher-shell -u neo4j -p x 'match (n) detach delete n'",
    "docker compose -f docker-compose.test.yml exec neo4j-test cypher-shell 'return 1'",
    "docker exec cloud-sim-seshat-gateway sh -c 'echo cypher-shell'",
    "grep -rn 'docker exec cloud-sim-neo4j cypher-shell' docs/",
    "git commit -m 'Deny docker exec cloud-sim-neo4j cypher-shell'",
    "echo 'docker exec cloud-sim-neo4j cypher-shell -u neo4j'",
    "/opt/seshat/scripts/diag/seshat-diag neo4j 'MATCH (n) RETURN count(n)'",
    "/opt/seshat/scripts/diag/seshat-diag neo4j-test 'MATCH (n) RETURN count(n)'",
    "/opt/seshat/scripts/diag/seshat-diag pg 'select count(*) from sessions'",
    "/opt/seshat/scripts/diag/seshat-diag pg-test 'select 1'",
    "/opt/seshat/scripts/diag/seshat-diag pg 'select 1 -- docker exec cloud-sim-postgres psql -c x'",
    # psql on the host is the business of the settings.json ask rule, not of this guard
    f'psql "$AGENT_DATABASE_ADMIN_URL" -f {MIGRATION}',
    # not parseable: bash refuses it, so nothing runs
    "echo 'unterminated docker exec cloud-sim-postgres psql -c x",
]


@pytest.mark.parametrize("command", TICKET_FIVE)
def test_ac1_the_five_ticket_commands_are_denied(command: str) -> None:
    assert decide(command) == "deny"


@pytest.mark.parametrize("command", DENIED)
def test_ac4_each_form_of_sql_in_the_production_container_is_denied(command: str) -> None:
    assert decide(command) == "deny"


@pytest.mark.parametrize("command", NEO4J_DENIED)
def test_ac5_cypher_shell_and_a_load_in_the_production_neo4j_container_are_denied(
    command: str,
) -> None:
    assert decide(command) == "deny"


@pytest.mark.parametrize("command", NEO4J_ASKED)
def test_a_neo4j_client_in_a_container_that_cannot_be_named_asks(command: str) -> None:
    assert decide(command) == "ask"


def test_the_neo4j_message_names_the_wrapper_and_the_owner() -> None:
    payload = {"tool_name": "Bash", "tool_input": {"command": f"{NEO4J} cypher-shell 'return 1'"}}
    done = subprocess.run(
        ["bash", str(HOOK)], input=json.dumps(payload), capture_output=True, text=True, env=ENV
    )
    reason = json.loads(done.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
    assert "scripts/diag/seshat-diag neo4j" in reason
    assert "reviewed script" in reason and "owner" in reason


@pytest.mark.parametrize("command", ASKED)
def test_a_tracked_migration_file_or_an_unresolved_target_asks(command: str) -> None:
    assert decide(command) == "ask"


@pytest.mark.parametrize("command", PASSED)
def test_text_that_only_mentions_the_command_passes(command: str) -> None:
    assert decide(command) == ""


def test_the_worst_segment_wins() -> None:
    assert decide(f"{PROD} < {MIGRATION}; {PROD} -c 'select 1'") == "deny"
    assert decide(f"{PROD} -c 'select 1'; {PROD} < {MIGRATION}") == "deny"


def test_a_tracked_file_must_be_under_docker_postgres(tmp_path: Path) -> None:
    assert decide(f"{PROD} < README.md") == "deny"
    assert decide(f"{PROD} < scripts/diag/seshat-diag") == "deny"


def test_a_symlink_in_docker_postgres_cannot_reach_another_file(tmp_path: Path) -> None:
    target = tmp_path / "evil.sql"
    target.write_text("select 1;\n")
    link = REPO / "docker" / "postgres" / "migrations" / "zz_fre1926_link.sql"
    link.symlink_to(target)
    try:
        assert decide(f"{PROD} < {link}") == "deny"
    finally:
        link.unlink()


def test_a_tracked_file_of_another_repository_is_denied(tmp_path: Path) -> None:
    other = tmp_path / "other"
    (other / "docker" / "postgres").mkdir(parents=True)
    (other / "docker" / "postgres" / "x.sql").write_text("select 1;\n")
    for args in (
        ["init", "-q"],
        ["add", "."],
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"],
    ):
        subprocess.run(["git", "-C", str(other), *args], check=True, capture_output=True)
    assert decide(f"{PROD} < {other}/docker/postgres/x.sql") == "deny"
    assert decide(f"{PROD} < docker/postgres/x.sql", cwd=other) == "ask"


def _committed_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "docker" / "postgres" / "migrations").mkdir(parents=True)
    (repo / "docker" / "postgres" / "migrations" / "0001_x.sql").write_text("select 1;\n")
    for args in (
        ["init", "-q"],
        ["add", "."],
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    return repo


def test_the_file_must_equal_head(tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path)
    path = repo / "docker" / "postgres" / "migrations" / "0001_x.sql"
    command = f"{EXACT} < docker/postgres/migrations/0001_x.sql"
    assert decide(command, cwd=repo) == "ask"  # committed: ask
    path.write_text("drop table sessions;\n")
    assert decide(command, cwd=repo) == "deny"  # edited in the working tree
    subprocess.run(["git", "-C", str(repo), "add", str(path)], check=True, capture_output=True)
    assert decide(command, cwd=repo) == "deny"  # staged, not committed
    subprocess.run(
        ["git", "-C", str(repo), "checkout", "HEAD", "--", str(path)],
        check=True,
        capture_output=True,
    )
    assert decide(command, cwd=repo) == "ask"  # back to HEAD


def test_a_new_file_that_is_not_in_head_is_denied(tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path)
    new = repo / "docker" / "postgres" / "migrations" / "0002_new.sql"
    new.write_text("select 1;\n")
    subprocess.run(
        ["git", "-C", str(repo), "add", str(new)], check=True, capture_output=True
    )  # tracked, not committed
    command = f"{EXACT} < docker/postgres/migrations/0002_new.sql"
    assert decide(command, cwd=repo) == "deny"


def test_a_symlink_as_a_redirect_source_cannot_reach_another_file(tmp_path: Path) -> None:
    target = tmp_path / "evil.sql"
    target.write_text("select 1;\n")
    link = REPO / "docker" / "postgres" / "migrations" / "zz_fre1926_redirect_link.sql"
    link.symlink_to(target)
    try:
        assert decide(f"docker exec -i cloud-sim-postgres psql -U agent < {link}") == "deny"
    finally:
        link.unlink()


def test_an_untracked_sql_file_in_docker_postgres_is_denied() -> None:
    fresh = REPO / "docker" / "postgres" / "migrations" / "zz_fre1926_untracked.sql"
    fresh.write_text("select 1;\n")
    try:
        assert decide(f"{PROD} < {fresh}") == "deny"
    finally:
        fresh.unlink()


def test_the_eval_container_keeps_the_read_only_shape_check() -> None:
    assert (
        decide(
            "docker exec cloud-sim-postgres-eval psql -U agent -d personal_agent -tAc 'select 1'"
        )
        == "allow"
    )


def test_the_production_container_is_never_auto_allowed() -> None:
    for command in (f"{PROD} -tAc 'select 1'", f"{PROD} -c 'select count(*) from api_costs;'"):
        assert decide(command) != "allow"


def test_the_message_names_the_wrapper() -> None:
    payload = {"tool_name": "Bash", "tool_input": {"command": f"{PROD} -c 'select 1'"}}
    done = subprocess.run(
        ["bash", str(HOOK)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=False,
        env=ENV,
    )
    reason = json.loads(done.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
    assert "scripts/diag/seshat-diag pg" in reason


# Error paths: a hook error must never block every Bash command.
@pytest.mark.parametrize(
    "stdin", ["", "not json", "[]", '{"tool_input": null}', '{"tool_input": {}}']
)
def test_a_bad_payload_says_nothing_and_exits_zero(stdin: str) -> None:
    done = subprocess.run(
        ["bash", str(HOOK)], input=stdin, capture_output=True, text=True, check=False, env=ENV
    )
    assert (done.returncode, done.stdout) == (0, "")


def _guard_module() -> object:
    sys.path.insert(0, str(HOOKS))
    try:
        spec = importlib.util.spec_from_file_location(
            "prod_substrate_guard", HOOKS / "prod_substrate_guard.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module  # a dataclass looks its module up here
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(HOOKS))


def test_a_bug_in_the_guard_asks_for_the_production_container_and_is_silent_otherwise() -> None:
    guard = _guard_module()
    named = guard.fallback(f"{PROD} -c 'select 1'")  # type: ignore[attr-defined]
    assert named is not None and named.decision == "ask"
    neo4j = guard.fallback(f"{NEO4J} cypher-shell 'return 1'")  # type: ignore[attr-defined]
    assert neo4j is not None and neo4j.decision == "ask"
    assert guard.fallback("docker exec cloud-sim-neo4j cat /logs/neo4j.log") is None  # type: ignore[attr-defined]
    assert guard.fallback("git status") is None  # type: ignore[attr-defined]
    assert guard.fallback("docker exec cloud-sim-postgres-eval psql -c x") is None  # type: ignore[attr-defined]
    assert guard.fallback("grep psql file") is None  # type: ignore[attr-defined]


def test_the_hook_exits_zero_when_the_guard_raises(tmp_path: Path) -> None:
    for name in ("allow-readonly-psql.sh", "allow-readonly-psql.py", "role_commands.py"):
        shutil.copy(HOOKS / name, tmp_path / name)
    (tmp_path / "prod_substrate_guard.py").write_text(
        "import re\n"
        "from dataclasses import dataclass\n"
        "@dataclass\nclass Verdict:\n    decision: str\n    reason: str\n"
        "def evaluate(command, cwd=None):\n    raise RuntimeError('seeded fault')\n"
        "def fallback(command):\n"
        "    return Verdict('ask', 'fault') if 'cloud-sim-postgres' in command and 'psql' in command else None\n"
    )
    hook = tmp_path / "allow-readonly-psql.sh"
    assert decide(f"{PROD} -c 'select 1'", hook=hook) == "ask"
    assert decide("git status", hook=hook) == ""


def test_the_dispatch_policy_stays_open() -> None:
    settings = json.loads((REPO / ".claude" / "settings.json").read_text())
    commands = [
        h["command"]
        for e in settings["hooks"]["PreToolUse"]
        for h in e["hooks"]
        if "allow-readonly-psql" in h["command"]
    ]
    assert len(commands) == 1 and commands[0].endswith("allow-readonly-psql.sh open")


@pytest.mark.parametrize("command", NEO4J_DENIED[:3])
def test_ac5_seeded_negative_the_old_hook_says_nothing_about_cypher_shell(
    command: str, tmp_path: Path
) -> None:
    old = _old_hook(tmp_path)
    if old is None:
        pytest.skip(f"commit {OLD_COMMIT} is not in this clone (shallow checkout)")
    assert decide(command, hook=old) == ""  # the hole: nothing stops it
    assert decide(command) == "deny"


# AC-2: the seeded negative. The old hook auto-allows every one of the five.
def _old_hook(tmp_path: Path) -> Path | None:
    files = {}
    for name in ("allow-readonly-psql.sh", "allow-readonly-psql.py"):
        shown = subprocess.run(
            ["git", "show", f"{OLD_COMMIT}:.claude/hooks/{name}"],
            cwd=REPO, capture_output=True, text=True, check=False,
        )  # fmt: skip
        if shown.returncode != 0:
            return None
        files[name] = shown.stdout
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    return tmp_path / "allow-readonly-psql.sh"


@pytest.mark.parametrize("command", TICKET_FIVE)
def test_ac2_seeded_negative_the_old_hook_allows_each_of_the_five(
    command: str, tmp_path: Path
) -> None:
    old = _old_hook(tmp_path)
    if old is None:
        pytest.skip(f"commit {OLD_COMMIT} is not in this clone (shallow checkout)")
    assert decide(command, hook=old) == "allow"  # the defect
    assert decide(command) == "deny"  # the fix
