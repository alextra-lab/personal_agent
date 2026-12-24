# Idle stop of the test stack (FRE-1979)

`seshat-test-stack-idle-stop.timer` runs `scripts/infra_test_stack.py idle-stop` every 5 minutes.
The script stops Postgres, Elasticsearch and Neo4j of `docker-compose.test.yml` when no test used
them for 30 minutes. It does nothing while `/tmp/seshat-pytest.lock` is held. See `tests/CLAUDE.md`.

## Install (once, as root, after the merge)

```bash
sudo install -m 644 /opt/seshat/docker/test-stack/seshat-test-stack-idle-stop.service /etc/systemd/system/
sudo install -m 644 /opt/seshat/docker/test-stack/seshat-test-stack-idle-stop.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now seshat-test-stack-idle-stop.timer
```

Check the `User=` line of the service first. It must name the account that runs the tests.

## Look and undo

```bash
systemctl list-timers seshat-test-stack-idle-stop.timer
journalctl -u seshat-test-stack-idle-stop.service -n 20
sudo systemctl disable --now seshat-test-stack-idle-stop.timer   # the stack then stays up again
```
