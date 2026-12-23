"""S3: `git add` of a file that holds secrets."""

from __future__ import annotations

import pytest

from aiteam.services.tool_guard import secret_files

from ._guarding import advised, guard


class TestSafetyS3GitAddSensitive:
    """S3: `git add` of a secret-bearing file is hard-blocked.

    Only the path operands of a real `git add` are judged, on their basename.
    The old check matched substrings of the whole command line: 27 blocks in two
    months, none of them a real secret.
    """

    @pytest.mark.parametrize(
        "cmd, hit",
        [
            pytest.param("git add .env", ".env", id="env"),
            pytest.param("git add server.pem", ".pem", id="pem"),
            pytest.param("git add ~/.ssh/id_rsa", "id_rsa", id="id-rsa"),
            pytest.param("git add secret.key", ".key", id="key"),
            pytest.param("git add config/.env.local", ".env", id="env-local-in-subdir"),
            pytest.param("git add '.env*'", ".env", id="env-glob"),
            pytest.param('git add "my dir/.env"', ".env", id="quoted-path-with-space"),
            pytest.param("git add -f -- .env", ".env", id="flags-and-double-dash"),
            pytest.param("git -C sub add .env", ".env", id="git-C"),
            pytest.param("git add a.py && git add .env", ".env", id="second-git-add"),
            pytest.param("git add a.py .env.example .env", ".env", id="second-operand"),
            pytest.param("git add a.py; git commit -qm x; git add .env", ".env", id="after-commit"),
            pytest.param("bash -lc 'cd sub && git add .env'", ".env", id="bash-lc"),
            pytest.param('bash -o pipefail -c "git add id_rsa"', "id_rsa", id="bash-o-c"),
            pytest.param('eval "git add server.pem"', ".pem", id="eval"),
            pytest.param("bash -c -- 'git add .env'", ".env", id="bash-c-double-dash"),
            pytest.param("sh -c -e 'git add .env'", ".env", id="sh-c-option-after-c"),
            pytest.param("bash <<< 'git add .env'", ".env", id="here-string"),
            pytest.param("bash -s <<<'git add .env'", ".env", id="here-string-joined"),
            pytest.param("git add .\\config\\.env", ".env", id="windows-backslash-path"),
            pytest.param(
                "git add C:\\Users\\me\\.ssh\\id_rsa", "id_rsa", id="windows-drive-path"
            ),
            pytest.param("git stage .env", ".env", id="git-stage-synonym"),
            pytest.param("git add ~/.ssh/id_ed25519", "id_ed25519", id="id-ed25519"),
            pytest.param('git add "$HOME/.env"', ".env", id="variable-dir-sensitive-name"),
        ],
    )
    def test_sensitive_operand_is_blocked(self, cmd: str, hit: str, tmp_path):
        blocked, err, _ = guard(cmd, tmp_path)
        assert blocked, cmd
        assert "OS BLOCK" in err and hit in err

    @pytest.mark.parametrize(
        "cmd",
        [
            pytest.param('git add src/app.py && git commit -m "load .env lazily"', id="commit-message"),
            pytest.param('echo "never git add .env"', id="echo-string"),
            pytest.param("grep -rn 'git add .env' docs", id="grep-pattern"),
            pytest.param("git add .env.example", id="example-template"),
            pytest.param("git add config/.env.sample x.pem.template", id="sample-and-template"),
            pytest.param("git add .environment.ts", id="env-prefix-only"),
            pytest.param("git add -A ':!.env'", id="exclude-pathspec"),
            pytest.param("git diff -- .env && git add README.md", id="other-git-verb"),
            pytest.param("git add src/main.py", id="plain-source"),
            pytest.param("cat > .env.example <<'EOF'\ngit add .env\nEOF", id="heredoc-body"),
            pytest.param("git add .env.dist", id="dist-template"),
            pytest.param("git add ~/.ssh/id_rsa.pub ~/.ssh/id_ed25519.pub", id="public-keys"),
            pytest.param("bash -c 'cat' <<< 'git add .env'", id="here-string-is-data-for-c"),
            pytest.param("bash deploy.sh -c 'git add .env'", id="script-file-arguments"),
        ],
    )
    def test_text_mentions_and_templates_pass(self, cmd: str, tmp_path):
        blocked, err, _ = guard(cmd, tmp_path)
        assert not blocked, err

    @pytest.mark.parametrize(
        "cmd",
        [
            pytest.param("git add $FILE", id="variable"),
            pytest.param('git add "$(cat changed.txt)"', id="command-substitution"),
            pytest.param("git ls-files -m | xargs git add", id="xargs"),
            pytest.param("find . -name '*.cfg' -exec git add {} +", id="find-exec"),
            pytest.param("git add --pathspec-from-file=list.txt", id="pathspec-from-file"),
            pytest.param('eval "git add $F"', id="eval-with-variable-operand"),
        ],
    )
    def test_runtime_operands_are_not_guessed_but_flagged(self, cmd: str, tmp_path):
        """The file only exists at runtime: never a block on a guess, one advisory instead."""
        blocked, err, warnings = guard(cmd, tmp_path)
        assert not blocked, err
        flagged = [w for w in warnings if "运行时才确定" in w]
        assert len(flagged) == 1, warnings

    @pytest.mark.parametrize(
        "cmd",
        [
            pytest.param('git add "$SRC/app.py"', id="variable-dir-visible-name"),
            pytest.param('git add "$NAME.example"', id="variable-template"),
            pytest.param("git add src/app.py", id="literal"),
        ],
    )
    def test_visible_or_unrelated_operands_are_not_flagged(self, cmd: str, tmp_path):
        blocked, err, warnings = guard(cmd, tmp_path)
        assert not blocked, err
        assert not any("运行时才确定" in w for w in warnings), warnings

    def test_a_script_the_line_does_not_hold_is_a_program_of_its_own(self, tmp_path):
        """`eval "$CMD"` runs a script that is not on the line: like `./cleanup.sh`, S3, S4 and S5 read only what
        the line shows, and let it through (design §3.5, the channels; ruling of 11-30)."""
        assert secret_files.check('eval "$CMD"', str(tmp_path)) == []
        blocked, err, _ = guard('eval "$CMD"', tmp_path)
        assert not blocked, err

    def test_git_add_credentials_produces_warning(self, tmp_path):
        """A credentials-looking name warns (a name is not proof), never blocks."""
        blocked, _, warnings = guard("git add credentials.json", tmp_path)
        assert not blocked
        assert any("credentials" in w.lower() for w in warnings)

    def test_credentials_in_a_commit_message_is_not_warned(self, tmp_path):
        blocked, _, warnings = guard('git add a.py && git commit -m "rotate credentials"', tmp_path)
        assert not blocked
        assert not any("凭据" in w for w in warnings)

    def test_non_bash_tool_git_add_not_checked(self):
        """S3 check only applies to Bash tool, not Write/Edit."""
        advised("Write", {"file_path": "src/config.py", "content": "x=1"})
