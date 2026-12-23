"""S1 and S2: reminders about a command or a written file, through the hook output Claude Code gets."""

from __future__ import annotations

import pytest

from ._guarding import advised, guard

# ===========================================================================
# Safety Rule S1: Dangerous Bash commands (warnings; nothing here blocks)
# ===========================================================================


class TestSafetyS1DangerousBash:
    """S1: dangerous Bash commands get a warning.

    Recursive delete of the root or home directory itself is left to Claude
    Code's own dangerous-removal check, which parses the command and asks the
    user even in bypass mode. The regex that used to hard-block it here fired on
    home subdirectories and on quoted text (9 blocks, all of them false).
    """

    @pytest.mark.parametrize(
        "cmd",
        [
            pytest.param("rm -rf /", id="root"),
            pytest.param("rm -rf ~/", id="home-slash"),
            pytest.param("rm -rf ~", id="home"),
            pytest.param("rm -r /", id="root-r"),
            pytest.param("rm -Rf /", id="root-upper-R"),
            pytest.param("rm -rf ~/Desktop/facet-export", id="home-subdir"),
            pytest.param("rm -rf ~/.cache/chrome-headless", id="home-dot-subdir"),
            pytest.param("grep -n 'rm -rf ~' notes.txt", id="quoted-pattern"),
            pytest.param("python3 -c \"print('rm -rf /')\"", id="quoted-code"),
        ],
    )
    def test_root_home_and_subdirectory_deletes_are_not_blocked_here(self, cmd: str, tmp_path):
        blocked, err, warnings = guard(cmd, tmp_path)
        assert not blocked, err
        assert not any("OS BLOCK" in w for w in warnings)

    # rm -rf * → warning (not exit)
    def test_rm_rf_wildcard_produces_warning(self):
        """rm -rf * must produce a safety warning (not exit)."""
        warnings = advised("Bash", {"command": "rm -rf *"})
        assert any("递归删除" in w or "通配符" in w for w in warnings)

    # DROP TABLE → warning
    def test_drop_table_produces_warning(self):
        """SQL DROP TABLE must produce a safety warning."""
        warnings = advised("Bash", {"command": "psql -c 'DROP TABLE users'"})
        assert any("DROP" in w or "数据库" in w for w in warnings)

    def test_drop_database_produces_warning(self):
        """SQL DROP DATABASE must produce a safety warning."""
        warnings = advised("Bash", {"command": "DROP DATABASE production"})
        assert any("DROP" in w or "数据库" in w for w in warnings)

    def test_truncate_produces_warning(self):
        """SQL TRUNCATE must produce a safety warning."""
        warnings = advised("Bash", {"command": "TRUNCATE TABLE orders"})
        assert any("TRUNCATE" in w or "破坏性" in w for w in warnings)

    # git push --force → warning
    def test_force_push_produces_warning(self):
        """git push --force must produce a safety warning."""
        warnings = advised("Bash", {"command": "git push origin main --force"})
        assert any("force push" in w or "force" in w.lower() for w in warnings)

    # chmod 777 → warning
    def test_chmod_777_produces_warning(self):
        """chmod 777 must produce a safety warning."""
        warnings = advised("Bash", {"command": "chmod 777 /etc/passwd"})
        assert any("chmod 777" in w or "权限" in w for w in warnings)

    def test_safe_bash_command_no_s1_warning(self):
        """Normal safe Bash commands must not produce S1 warnings."""
        warnings = advised("Bash", {"command": "ls -la /tmp"})
        s1_keywords = ["危险", "rm -rf", "DROP", "force push", "chmod 777"]
        assert not any(any(kw in w for kw in s1_keywords) for w in warnings)

# ===========================================================================
# Regression: S1 heredoc false-positive (BUG-002)
# ===========================================================================


class TestSafetyS1HeredocFalsePositive:
    """Regression tests for BUG-002: S1 scanning heredoc content.

    Root cause: S1 was applied to the full command string including heredoc
    body, so a commit message mentioning a dangerous command was treated as
    that command. Fix: strip heredoc blocks before scanning (cmd_for_s1).
    """

    def test_git_commit_heredoc_with_rm_rf_not_blocked(self):
        """git commit whose message mentions 'rm -Rf /' must not be blocked."""
        cmd = (
            "git commit -m \"$(cat <<'EOF'\n"
            "fix: block rm -Rf / in safety check\n"
            "\n"
            "Root cause: rm -Rf / was not intercepted with uppercase -R flag.\n"
            "EOF\n"
            ')"'
        )
        advised("Bash", {"command": cmd})

    def test_git_commit_heredoc_drop_table_not_warned(self):
        """Commit message mentioning DROP TABLE must not produce a DB warning."""
        cmd = "git commit -m \"$(cat <<'EOF'\ndocs: explain why DROP TABLE orders was reverted\nEOF\n)\""
        warnings = advised("Bash", {"command": cmd})
        assert not any("DROP" in w or "数据库" in w for w in warnings)

    def test_command_before_the_heredoc_is_still_scanned(self):
        """Stripping the heredoc body must not hide the command in front of it."""
        cmd = "rm -rf * && git commit -m \"$(cat <<'EOF'\nsome safe message\nEOF\n)\""
        warnings = advised("Bash", {"command": cmd})
        assert any("通配符" in w for w in warnings)

# ===========================================================================
# Safety Rule S2: Hardcoded secrets in Write/Edit
# ===========================================================================


class TestSafetyS2HardcodedSecrets:
    """S2: Hardcoded secrets and .env file write detection."""

    @pytest.mark.parametrize(
        "content,field",
        [
            ('password = "supersecret"', "password"),
            ("secret='abc123'", "secret"),
            ('api_key = "sk-abc123"', "api_key"),
            ('token="ghp_xxxxx"', "token"),
        ],
    )
    def test_hardcoded_secret_in_write_produces_warning(self, content: str, field: str):
        """Hardcoded secret assignment in Write content must produce warning."""
        warnings = advised("Write", {"file_path": "src/config.py", "content": content})
        assert any("硬编码" in w or "环境变量" in w for w in warnings), (
            f"No secret warning for field={field}, content={content!r}"
        )

    @pytest.mark.parametrize(
        "content,field",
        [
            ('password = "supersecret"', "password"),
            ('api_key = "sk-xxx"', "api_key"),
        ],
    )
    def test_hardcoded_secret_in_edit_produces_warning(self, content: str, field: str):
        """Hardcoded secret in Edit new_string must also produce warning."""
        warnings = advised("Edit", {"file_path": "src/config.py", "new_string": content})
        assert any("硬编码" in w or "环境变量" in w for w in warnings)

    def test_env_placeholder_no_secret_warning(self):
        """os.environ.get usage is not flagged as a hardcoded secret."""
        warnings = advised("Write", {"file_path": "src/config.py", "content": "api_key = os.environ.get('API_KEY')"})
        assert not any("硬编码" in w for w in warnings)

    def test_write_to_env_file_produces_warning(self):
        """.env file writes must produce a gitignore reminder."""
        warnings = advised("Write", {"file_path": "/project/.env", "content": "API_KEY=secret"})
        assert any(".env" in w or "gitignore" in w.lower() for w in warnings)

    def test_edit_to_env_file_produces_warning(self):
        """.env file path in Edit also triggers the reminder."""
        warnings = advised("Edit", {"file_path": "/project/.env", "new_string": "NEW_KEY=value"})
        assert any(".env" in w or "gitignore" in w.lower() for w in warnings)

    def test_write_to_non_env_file_no_env_warning(self):
        """Writing to a regular .py file must not trigger the .env warning."""
        warnings = advised("Write", {"file_path": "src/main.py", "content": "print('hello')"})
        assert not any(".env" in w and "gitignore" in w.lower() for w in warnings)

    def test_non_write_edit_tool_no_s2_check(self):
        """S2 check must not apply to tools other than Write and Edit."""
        warnings = advised("Bash", {"command": "echo password='secret'"})
        assert not any("硬编码" in w for w in warnings)
