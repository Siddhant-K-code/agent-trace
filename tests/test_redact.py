"""Tests for secret redaction."""

import base64
import json
import os
import random
import re
import sys
import time
import tracemalloc
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from agent_trace import redact as redact_module
from agent_trace.redact import (
    SECRET_PATTERNS,
    SENSITIVE_KEYS,
    _contains_secret,
    redact_data,
    redact_data_with_status,
    redact_value,
    redaction_marker,
)

try:  # Python 3.11+
    from re import _parser as sre_parse
except ImportError:  # Python 3.10
    import sre_parse

KEY_MARKER = redaction_marker("private-key")
SUFFIX = "." * 3 + " (truncated)"


class TestRedactValue(unittest.TestCase):
    def test_openai_key(self):
        result = redact_value("sk-abc123def456ghi789jkl012mno345pqr678")
        self.assertEqual(result, redaction_marker("openai-key"))

    def test_github_token(self):
        result = redact_value("ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijkl")
        self.assertEqual(result, redaction_marker("github-token"))

    def test_github_pat(self):
        result = redact_value("github_pat_ABCDEFGHIJKLMNOPQRSTUV_1234567890")
        self.assertEqual(result, redaction_marker("github-token"))

    def test_aws_key(self):
        result = redact_value("AKIAIOSFODNN7EXAMPLE")
        self.assertEqual(result, redaction_marker("aws-access-key"))

    def test_aws_temporary_key(self):
        temp_key = "AS" + "IA" + "IOSFODNN7EXAMPLE"
        self.assertEqual(redact_value(temp_key), redaction_marker("aws-access-key"))
        self.assertEqual(
            redact_value("AWS_ACCESS_KEY_ID=" + temp_key),
            "AWS_ACCESS_KEY_ID=" + redaction_marker("aws-access-key"),
        )

    def test_bearer_token(self):
        result = redact_value("Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.test")
        self.assertIn(redaction_marker("bearer-token"), result)

    def test_connection_string(self):
        result = redact_value("postgres://user:pass@host:5432/db")
        self.assertEqual(result, redaction_marker("connection-string"))

    def test_jwt(self):
        jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
        result = redact_value(jwt)
        self.assertEqual(result, redaction_marker("jwt"))

    def test_anthropic_key(self):
        result = redact_value("sk-ant-api03-abcdefghijklmnopqrstuvwxyz")
        self.assertEqual(result, redaction_marker("anthropic-key"))

    def test_slack_token(self):
        # Use a clearly fake token that still matches the xox[bpras]-... pattern
        result = redact_value("xoxb-fake-test-token-value")
        self.assertEqual(result, redaction_marker("slack-token"))

    def test_slack_app_and_rotating_tokens(self):
        marker = redaction_marker("slack-token")
        cases = {
            "app-level": SLACK_APP_TOKEN,
            "workflow": SLACK_WORKFLOW_TOKEN,
            "rotating app-level": "xoxe" + ".xapp-1-" + "Ab12" * 10,
            "refresh": SLACK_REFRESH_TOKEN,
            # sk-, key- and token- would match inside this body.
            "generic prefix in the body": SLACK_WORKFLOW_TOKEN + "-key-" + "A1b2" * 5,
        }
        for name, token in cases.items():
            with self.subTest(name):
                self.assertEqual(redact_value("TOKEN=" + token + "."), "TOKEN=" + marker + ".")
                self.assertEqual(redact_value("Bearer " + token), "Bearer " + marker)
                self.assertEqual(redact_data({"output": [token]}), {"output": [marker]})

    def test_names_with_a_slack_prefix_are_kept(self):
        for text in (
            "xapp" + "-frame-python-configuration-file",
            "xapp" + "-1-6c8f9d7b5-x2x4q",
            "the prefixes are xapp-, xwfp-, xoxe.xapp- and xoxe-.",
        ):
            with self.subTest(text):
                self.assertEqual(redact_value(text), text)

    def test_private_key(self):
        key = "-----BEGIN PRIVATE KEY-----\nabc123\n-----END PRIVATE KEY-----"
        result = redact_value(key)
        self.assertEqual(result, redaction_marker("private-key"))

    def test_basic_auth_url(self):
        result = redact_value("https://alice:secret@example.com/path")
        self.assertEqual(result, f"https://{redaction_marker('basic-auth')}@example.com/path")

    def test_url_password_without_user_name(self):
        marker = redaction_marker("basic-auth")
        for scheme in ("rediss", "valkey", "amqps", "https"):
            with self.subTest(scheme=scheme):
                self.assertEqual(
                    redact_value(f"{scheme}://:hunter2@example.com:6380/0"),
                    f"{scheme}://{marker}@example.com:6380/0",
                )
        for url in ("http://:8080/a@b", "https://example.com:8080/", "ssh://git@example.com/x"):
            with self.subTest(url=url):
                self.assertEqual(redact_value(url), url)

    def test_safe_string_unchanged(self):
        result = redact_value("hello world")
        self.assertEqual(result, "hello world")

    def test_file_path_unchanged(self):
        result = redact_value("/usr/local/bin/python3")
        self.assertEqual(result, "/usr/local/bin/python3")

    def test_inline_redaction(self):
        result = redact_value("Authorization: Bearer sk-abc123def456ghi789jkl012mno345pqr678")
        self.assertIn("[REDACTED:", result)
        self.assertNotIn("sk-abc", result)


class TestUrlParameters(unittest.TestCase):
    MARKER = redaction_marker("sensitive")

    def test_sensitive_parameters(self):
        for text in (
            "https://api.example.com/v1?api_key={}",
            "https://api.example.com/v1?user=ann&access_token={}&page=2",
            "https://example.com/callback#access_token={}&token_type=bearer",
            "curl 'https://example.com/?token={}' | jq .",
            '{{"url": "https://example.com/?a=1\\u0026token={}\\u0026b=2"}}',
            '<a href="https://example.com/?a=1&amp;token={}&amp;b=2">',
            "postgresql://db/app?user=me&password={}",
            "jdbc:postgresql://db/app?user=me&password={}&ssl=true",
            "jdbc:sqlserver://db:1433;user=sa;Password={};encrypt=true",
            "rediss://db:6379/0?password={}",
            # After a parameter that is not sensitive.
            "https://app.example/cb?x=1#access_token={}",
            "https://example.com/login?next=https://o.example/?token={}",
            "https://example.com/p?a=1;password={}",
            "https://a.example/?token={0} https://b.example/?a=1&Client-Secret={0}",
        ):
            with self.subTest(text=text):
                secret = text.format("hunter2")
                self.assertEqual(redact_value(secret), text.format(self.MARKER))
                self.assertTrue(_contains_secret(secret))
                self.assertFalse(_contains_secret(text.format(self.MARKER)))

    def test_the_whole_value_is_redacted(self):
        self.assertEqual(
            redact_value("https://example.com/?password=a;b#c=d%26)&e=f"),
            f"https://example.com/?password={self.MARKER}&e=f",
        )

    def test_value_in_braces(self):
        url = "jdbc:sqlserver://h;user=sa;password={};encrypt=true"
        for value in ("{ab;cd}", "{my pass}", "{a}};b}", "{a{;b}", "{ab={cd;ef}", "{it's \"x\"}", "{" + "a" * 128 + "}", "{" + "}}" * 8 + "}"):
            with self.subTest(value=value):
                self.assertEqual(redact_value(url.format(value)), url.format(self.MARKER))
        # Without the last brace it is a value like any other.
        self.assertEqual(redact_value(url.format("{ab")), url.format(self.MARKER))
        self.assertEqual(
            redact_value("jdbc:sqlserver://h;app={my app};password=x y"),
            f"jdbc:sqlserver://h;app={{my app}};password={self.MARKER} y",
        )

    def test_longest_value_in_braces(self):
        # Its first "}" is 1161 characters after its "{". The space right
        # after the "{" ends the plain URL characters as early as it can.
        chunk = "x;" * 64
        value = "{ " + chunk[1:] + ("{" + chunk) * 8 + "}"
        url = "jdbc:sqlserver://h;user=sa;password={};encrypt=true"
        self.assertEqual(value.index("}"), 1161)
        self.assertEqual(redact_value(url.format(value)), url.format(self.MARKER))

    def test_a_token_with_its_own_pattern_keeps_its_marker(self):
        token = "ghp" + "_" + "A" * 36
        self.assertEqual(
            redact_value(f"https://example.com/?token={token}&a=1"),
            f"https://example.com/?token={redaction_marker('github-token')}&a=1",
        )
        # Only a part of this one matches a pattern.
        self.assertEqual(
            redact_value("https://example.com/?token=XY" + "a1" * 20 + "ZZ"),
            f"https://example.com/?token={self.MARKER}",
        )

    def test_other_text_is_kept(self):
        for text in (
            "https://example.com/?page_token=abc&tokens=3&secretary=ann",
            "https://example.com/?token=&password",
            "https://example.com/token=abc/password",
            "https://example.com/?q=password",
            "https://example.com/ ?token=abc",
            "find?token=abc",
            "jdbc:sqlserver://db:1433;user=sa;encrypt=true",
        ):
            with self.subTest(text=text):
                self.assertEqual(redact_value(text), text)
                self.assertFalse(_contains_secret(text))


class TestHeaderOptions(unittest.TestCase):
    MARKER = redaction_marker("sensitive")

    def assert_redacted(self, command, value):
        redacted = redact_value(command)
        self.assertEqual(redacted, command.replace(value, self.MARKER))
        self.assertTrue(_contains_secret(command))
        self.assertFalse(_contains_secret(redacted))

    def test_sensitive_headers(self):
        for command in (
            'curl -H "x-api-key: hunter2" https://a.example',
            "curl -H 'X-API-Key: hunter2' https://a.example",
            'curl -H "x-api-key:hunter2" https://a.example',
            'curl -H"x-api-key: hunter2" https://a.example',
            'curl -sSH "x-api-key: hunter2" https://a.example',
            "curl -H x-api-key:hunter2 https://a.example",
            'curl --header "x-api-key: hunter2" https://a.example',
            "wget --header='x-api-key: hunter2' https://a.example",
            'curl -H "Accept: */*" -H "x-api-key: hunter2" https://a.example',
            "sh -c 'curl -H x-api-key:hunter2'",
            'sh -c "curl -H \\"x-api-key: hunter2\\" https://a.example"',
            '{"cmd": "sh -c \\"curl -H \\\\\\"x-api-key: hunter2\\\\\\" u\\""}',
            # Cut before the last quote, or at the end of a line.
            'curl -H "x-api-key: hunter2',
            'curl -H "x-api-key: hunter2\nnext line',
            "curl -H x-api-key:hunter2 \\\n  https://a.example",
        ):
            with self.subTest(command=command):
                self.assert_redacted(command, "hunter2")

    def test_the_whole_value_is_redacted(self):
        for value in ("Basic dXNlcjpwYXNz", "my key", "it's", 'a\\"b', "a$b", "$A$B", "x $KEY y"):
            with self.subTest(value=value):
                self.assert_redacted(f'curl -H "Authorization: {value}" u', value)

    def test_each_header_is_redacted(self):
        self.assertEqual(
            redact_value("curl -H 'token: a1' -H 'Accept: b2' -H 'secret: c3'"),
            f"curl -H 'token: {self.MARKER}' -H 'Accept: b2' -H 'secret: {self.MARKER}'",
        )

    def test_a_token_with_its_own_pattern_keeps_its_marker(self):
        token = "ghp" + "_" + "A" * 36
        for header, want in (
            (f"Authorization: token {token}", f"Authorization: token {redaction_marker('github-token')}"),
            ("Authorization: Bearer abc.def", f"Authorization: {redaction_marker('bearer-token')}"),
        ):
            with self.subTest(header=header):
                self.assertEqual(redact_value(f'curl -H "{header}" u'), f'curl -H "{want}" u')

    def test_other_text_is_kept(self):
        for text in (
            'curl -H "x-api-key: $API_KEY" https://a.example',
            'curl -H "Authorization: Bearer ${TOKEN}" https://a.example',
            'curl -H "x-api-key: $env:API_KEY" https://a.example',
            "curl -H 'x-api-key: '\"$API_KEY\"",
            'curl -H "Content-Type: application/json" https://a.example',
            'curl -H "x-api-key-id: 12" https://a.example',
            'curl -H "x-api-key;" https://a.example',
            'curl -H "x-api-key:" https://a.example',
            "The x-api-key: header holds the key.",
            "docker -H tcp://10.0.0.1:2375 ps",
            "grep -H password: config.yml",
            "x-H token:abc",
        ):
            with self.subTest(text=text):
                self.assertEqual(redact_value(text), text)
                self.assertFalse(_contains_secret(text))


class TestAssignments(unittest.TestCase):
    MARKER = redaction_marker("sensitive")

    def assert_redacted(self, text, value="hunter2"):
        redacted = redact_value(text)
        self.assertEqual(redacted, text.replace(value, self.MARKER, 1))
        self.assertTrue(_contains_secret(text))
        self.assertFalse(_contains_secret(redacted))
        self.assertEqual(redact_value(redacted), redacted)

    def assert_kept(self, text):
        self.assertEqual(redact_value(text), text)
        self.assertFalse(_contains_secret(text))

    def test_env_lines(self):
        for text in (
            "DATABASE_PASSWORD=hunter2",
            "export GITHUB_TOKEN=hunter2",
            'export API_KEY="hunter2"',
            'declare -x API_TOKEN="hunter2"',
            "readonly DB_PASSWORD=hunter2",
            "set API_TOKEN=hunter2",
            "setx API_TOKEN hunter2",
            'setx /M API_TOKEN "hunter2"',
            "env DB_PASSWORD=hunter2 ./run",
            "PGHOST=db PGPASSWORD=hunter2 psql",
            "cd app && DB_PASSWORD=hunter2 npm test",
            "MYSQL_PWD=hunter2",
            "SMTP_PASS=hunter2",
            "DJANGO_SECRET_KEY=hunter2",
            "SECRET_KEY_BASE=hunter2",
            "AWS_SECRET_ACCESS_KEY=hunter2",
            "  - DB_PASSWORD=hunter2",
            "`DB_PASSWORD=hunter2`",
            'X="TOKEN=hunter2"',
            "TOKEN=hunter2\nHOME=/root",
            "# DB_PASSWORD=hunter2",
            "+DB_PASSWORD=hunter2",
            "-DB_PASSWORD=hunter2",
            "     1\tDB_PASSWORD=hunter2",
            # A removed diff line, as cat -n or Claude Code prints a patch.
            "     2\t-DB_PASSWORD=hunter2",
            "     2\u2192-DB_PASSWORD=hunter2",
            "\\n     2\\t-DB_PASSWORD=hunter2",
            # The JSON-escaped arrow of a line number.
            '{"text": "\\n     5\\u2192API_TOKEN=hunter2"}',
            '{"text": "\\n     5\\u2192-API_TOKEN=hunter2"}',
            ".env:3:DB_PASSWORD=hunter2",
            '$env:API_TOKEN="hunter2"',
            'x = "a TOKEN="hunter2',
        ):
            with self.subTest(text=text):
                self.assert_redacted(text)

    def test_names_of_any_case(self):
        for text in (
            "password=hunter2",
            "spring.datasource.password=hunter2",
            "client-secret=hunter2",
            "     1→password=hunter2",
            "     2\t-password=hunter2",
            "     2→-spring.datasource.password=hunter2",
            # Only the line prefix may come before the escaped arrow.
            '{"text": "\\n     5\\u2192password=hunter2"}',
            "config.ini:3:password=hunter2",
            "//registry.npmjs.org/:_authToken=hunter2",
            "export db_password=hunter2",
            "docker run --env=db_password=hunter2 img",
            "docker build --build-arg npm_token=hunter2 .",
            "helm install db --set auth.password=hunter2",
            "helm install db --set-string auth.password=hunter2",
            "jwt.signingkey=hunter2",
        ):
            with self.subTest(text=text):
                self.assert_redacted(text)

    def test_options(self):
        for text in (
            "docker run -e DB_PASSWORD=hunter2 -e FOO=bar img",
            'docker run -e "FOO=" -e API_TOKEN=hunter2 img',
            'docker run -e "FOO=1" -e API_TOKEN="hunter2" img',
            'kubectl run x --env="API_TOKEN=hunter2"',
            "kubectl run x --env API_TOKEN=hunter2",
            "kubectl create secret generic db --from-literal=password=hunter2",
            "kubectl create secret generic db --from-literal=DB_PASSWORD=hunter2",
            # An optional quote after the lead.
            'docker run -e "db_password=hunter2" img',
            "export 'api_token=hunter2'",
            # A name after -- or -D, in any case.
            "mysql -u root --password=hunter2 db",
            "kubectl --token=hunter2 get pods",
            "docker login -u me --password=hunter2",
            "java -Dspring.datasource.password=hunter2 -jar app.jar",
            "mvn -DDB_PASSWORD=hunter2 test",
            "JAVA_OPTS=-Ddb.password=hunter2",
            '["mysql", "--password=hunter2"]',
            '"cmd": "mysql \\\\\\n--password=hunter2"',
            # A systemd unit.
            "Environment=API_TOKEN=hunter2",
            "Environment=db_password=hunter2",
            'Environment="API_TOKEN=hunter2"',
        ):
            with self.subTest(text=text):
                self.assert_redacted(text)

    def test_options_that_are_not_assignments_are_kept(self):
        for text in (
            # A shell splits words only at a space, a tab or a line break.
            "\v--password=hunter2",
            "\f--password=hunter2",
            "\u00a0--password=hunter2",
            "usage: tool [--password=PASSWORD]",
            "(--password=x)",
            "a x--password=y",
            "--token-file=/run/token",
            "--max-tokens=5",
            'mysql --password="$MYSQL_PWD" db',
            "-Dfile.encoding=UTF-8",
            "Environment=PATH=/usr/bin",
        ):
            with self.subTest(text=text):
                self.assert_kept(text)

    def test_json_text(self):
        for text in (
            '"Env": ["PATH=/usr/bin", "DB_PASSWORD=hunter2", "EMPTY_TOKEN="]',
            '{"stdout": "PATH=/bin\\nDB_PASSWORD=hunter2\\nHOME=/root"}',
            '{"stdout": "a\\tTOKEN=hunter2"}',
            '{"cmd": "export TOKEN=\\"hunter2\\" && run"}',
            '{"stdout": "[db]\\n     2\\tpassword=hunter2\\n"}',
            '{"s": "A: 1\\nDB_PASSWORD: hunter2\\nB: 2"}',
        ):
            with self.subTest(text=text):
                self.assert_redacted(text)

    def test_yaml_mappings(self):
        for text in (
            "DB_PASSWORD: hunter2",
            "  DB_PASSWORD: hunter2\n  DB_HOST: db",
            "      DB_PASSWORD:  hunter2",
            "  - API_TOKEN: hunter2",
            '  API_TOKEN: "hunter2"',
            "  API_TOKEN: 'hunter2'",
            "  API_TOKEN: hunter2 # rotated monthly",
            "+  API_TOKEN: hunter2",
            "     1→API_TOKEN: hunter2",
        ):
            with self.subTest(text=text):
                self.assert_redacted(text)

    def test_the_whole_value_is_redacted(self):
        for text, value in (
            ('DB_PASSWORD="my pass"', "my pass"),
            ("DB_PASSWORD='my pass'", "my pass"),
            ("TOKEN=$'a\\nb'", "a\\nb"),
            ('TOKEN="a\\"b"', 'a\\"b'),
            ('TOKEN="unterminated', "unterminated"),
            ("DB_PASSWORD=a&b", "a&b"),
            ("DB_PASSWORD=a\\b", "a\\b"),
            ("TOKEN=${TOKEN:-hunter2}", "${TOKEN:-hunter2}"),
            ('TOKEN="${TOKEN:-${OTHER:-hunter2}}"', "${TOKEN:-${OTHER:-hunter2}}"),
            ("TOKEN=${A:-${B:-${C:-${D:-hunter2}}}}", "${A:-${B:-${C:-${D:-hunter2}}}}"),
            # Defaults are read four deep.
            ("TOKEN=" + "${A:-" * 5 + "$B" + "}" * 5, "${A:-" * 5 + "$B" + "}" * 5),
            # The message of ${NAME:?message} is never the value; text after it is.
            ("TOKEN=${TOKEN:?}hunter2", "${TOKEN:?}hunter2"),
            ("TOKEN=${TOKEN:?msg}hunter2", "${TOKEN:?msg}hunter2"),
            ("TOKEN=${T:-${X:?}}hunter2", "${T:-${X:?}}hunter2"),
            # A lookup is kept only as one word.
            ('API_KEY="os.environ hunter2"', "os.environ hunter2"),
            # A command, template or placeholder must end in its closing text.
            ('DB_PASSWORD="<abc>hunter2"', "<abc>hunter2"),
            ('DB_PASSWORD="`hunter2"', "`hunter2"),
            ('DB_PASSWORD="{{hunter2"', "{{hunter2"),
            ("TOKEN=${TOKEN:-$(cmd)}hunter2", "${TOKEN:-$(cmd)}hunter2"),
            ("TOKEN=${TOKEN:-<x>}hunter2", "${TOKEN:-<x>}hunter2"),
            ("TOKEN=$(hunter2", "$(hunter2"),
            # Only spaces or tabs before code make the value empty.
            ('export PASSWORD="\v+hunter2"', "\v+hunter2"),
            ("TOKEN=changeme", "changeme"),
            ("TOKEN=12345", "12345"),
            ("DATABASE_URL=sqlserver://h?user=sa&pwd=hunter2", "sqlserver://h?user=sa&pwd=hunter2"),
            (
                "AZURE_STORAGE_CONNECTION_STRING=DefaultEndpointsProtocol=https;"
                "AccountName=a;AccountKey=abc==;EndpointSuffix=core.windows.net",
                "DefaultEndpointsProtocol=https;"
                "AccountName=a;AccountKey=abc==;EndpointSuffix=core.windows.net",
            ),
            ("GOOGLE_APPLICATION_CREDENTIALS=/home/u/key.json", "/home/u/key.json"),
        ):
            with self.subTest(text=text):
                self.assert_redacted(text, value)

    def test_what_follows_the_value_is_kept(self):
        for text, want in (
            ("TOKEN=hunter2 next", f"TOKEN={self.MARKER} next"),
            ('TOKEN="hunter2" next', f'TOKEN="{self.MARKER}" next'),
            ("q_token=hunter2&state=x", f"q_token={self.MARKER}&state=x"),
            ("TOKEN=hunter2\\nNEXT=1", f"TOKEN={self.MARKER}\\nNEXT=1"),
            (
                "TOKEN=a SECRET=b",
                f"TOKEN={self.MARKER} SECRET={self.MARKER}",
            ),
            # A JSON-escaped value also ends at a bare quote.
            ('TOKEN=\\"hunter2"def\\"', f'TOKEN=\\"{self.MARKER}"def\\"'),
            # A value in double quotes ends at the end of its line.
            ('TOKEN="hunter2\nmore"', f'TOKEN="{self.MARKER}\nmore"'),
            # The scan goes on after the closing text of a command.
            ("TOKEN=$(echo x) API_KEY=hunter2", f"TOKEN=$(echo x) API_KEY={self.MARKER}"),
            ("TOKEN=<a b> API_KEY=hunter2", f"TOKEN=<a b> API_KEY={self.MARKER}"),
        ):
            with self.subTest(text=text):
                self.assertEqual(redact_value(text), want)
                self.assertEqual(redact_value(want), want)

    def test_a_token_with_its_own_pattern_keeps_its_marker(self):
        token = "ghp" + "_" + "A" * 36
        self.assertEqual(
            redact_value(f"GITHUB_TOKEN={token}"),
            f"GITHUB_TOKEN={redaction_marker('github-token')}",
        )
        self.assertEqual(
            redact_value(f"GITHUB_TOKEN: {token}"),
            f"GITHUB_TOKEN: {redaction_marker('github-token')}",
        )
        # A value that a pattern redacted in part gets this marker.
        self.assertEqual(
            redact_value("DB_PASSWORD=pre" + "key-" + "a" * 16),
            f"DB_PASSWORD={self.MARKER}",
        )
        # The fallback after a lookup is not read as the value, as
        # docs/security.md says, but a token in it is still found.
        self.assertEqual(
            redact_value(f"GITHUB_TOKEN=os.getenv('GITHUB_TOKEN', '{token}')"),
            f"GITHUB_TOKEN=os.getenv('GITHUB_TOKEN', '{redaction_marker('github-token')}')",
        )

    def test_assignments_inside_a_command_are_read(self):
        for text in (
            "TOKEN=$(env API_KEY=hunter2 gettoken)",
            "TOKEN=$(docker run -e API_KEY=hunter2 img mint)",
            "TOKEN={{ API_KEY=hunter2 }}",
            "TOKEN=<a API_KEY=hunter2 >",
            "TOKEN=`env API_KEY=hunter2 gettoken`",
            # Its values end at the closing text.
            "TOKEN=$(env API_KEY=hunter2)",
            'TOKEN=$(env API_KEY="hunter2)',
            # A lead in the command counts.
            "TOKEN=$(env db_password=hunter2 gettoken)",
            # The command in quotes, or in a default.
            'export TOKEN="$(docker run -e API_KEY=hunter2 img mint)"',
            'TOKEN="$(env API_KEY=hunter2 gettoken)".',
            "TOKEN=${TOKEN:-$(env API_KEY=hunter2 gettoken)}",
            'TOKEN="$(env API_KEY=hunter2 $(cat f))"',
            # The closing text is looked for to the end of the line, so a
            # marker longer than the value cannot push it out of reach.
            "TOKEN=$(a API_KEY=hunter2 " + "b " * 120 + ")",
            "TOKEN=$(a API_KEY=hunter2 " + "b " * 2000 + ")",
            # The text inside is read up to four levels deep.
            "TOKEN=$(:TOKEN=$(:TOKEN=$(:TOKEN=$(:API_KEY=hunter2))))",
            "TOKEN=<#TOKEN=<#TOKEN=<#TOKEN=<#API_KEY=hunter2>>>>",
        ):
            with self.subTest(text=text):
                self.assert_redacted(text)
        for text in (
            "TOKEN=$(env FOO=bar gettoken)",
            "TOKEN=$(env API_KEY=$API_KEY gettoken)",
            'TOKEN="$(env API_KEY=$(cat f) gettoken)"',
            "TOKEN=$(a " + "b " * 2000 + ")",
            # Five levels deep is not read (_INSIDE_DEPTH).
            "TOKEN=$(:TOKEN=$(:TOKEN=$(:TOKEN=$(:TOKEN=$(:API_KEY=hunter2)))))",
            "TOKEN=<#TOKEN=<#TOKEN=<#TOKEN=<#TOKEN=<#API_KEY=hunter2>>>>>",
        ):
            with self.subTest(text=text):
                self.assert_kept(text)
        # In a command inside a command without quotes, the first ) closes
        # the outer one, so the inner command is cut short.
        text = "TOKEN=$(env API_KEY=$(cat f) x)"
        redacted = redact_value(text)
        self.assertEqual(redacted, f"TOKEN=$(env API_KEY={self.MARKER} f) x)")
        self.assertEqual(redact_value(redacted), redacted)

    def test_a_value_that_starts_like_code_after_a_string_is_empty(self):
        # The quote after "=" may close a string, so what follows is code or
        # the next item, not the value. A value that starts the same way is
        # kept too, as docs/security.md says.
        for text in (
            'export PASSWORD=" ;hunter2"',
            'export PASSWORD=" &hunter2"',
            'export PASSWORD=") hunter2"',
            'export PASSWORD=", hunter2"',
        ):
            with self.subTest(text=text):
                self.assert_kept(text)

    def test_a_lead_inside_a_value_read_before_does_not_count(self):
        # Redacting TOKEN's value removes the --set in it, so a second run
        # would not read _authToken as an assignment, and would find the one
        # inside its value. The first run reads it the same way.
        inner = "x_token=" + self.MARKER
        for text, want in (
            (
                'TOKEN=***--set _authToken="<k> \\n-x_token=hunter2"',
                f'TOKEN={self.MARKER} _authToken="<k> \\n-{inner}"',
            ),
            # The quote that closes TOKEN's value is not the lead's.
            (
                "TOKEN=\"x --set \"_authToken='<k> \\n-x_token=hunter2'",
                f"TOKEN=\"{self.MARKER}\"_authToken='<k> \\n-{inner}'",
            ),
        ):
            with self.subTest(text=text):
                redacted = redact_value(text)
                self.assertEqual(redacted, want)
                self.assertEqual(redact_value(redacted), redacted)
        # A lead after the value counts.
        self.assert_redacted("TOKEN=$X --set _authToken=hunter2")

    def test_yaml_values_on_other_lines_are_kept(self):
        # A block scalar header, null or an alias puts the value elsewhere:
        # the marker would replace the header and leave the value.
        for text in (
            "  DB_PASSWORD: |\n    <set in CI>",
            "  DB_PASSWORD: |-\n    <set in CI>",
            "  DB_PASSWORD: >-\n    <set in CI>",
            "  DB_PASSWORD: >+2\n      <set in CI>",
            "  DB_PASSWORD: | # rotated\n    <set in CI>",
            "  DB_PASSWORD: ~",
            "  DB_PASSWORD: *db_password",
        ):
            with self.subTest(text=text):
                self.assert_kept(text)
        self.assert_redacted("  DB_PASSWORD: hunter2\n  DB_HOST: db")

    def test_yaml_code_is_kept(self):
        for text in (
            "    API_KEY: Optional[str]",
            "    API_TOKEN: typing.Optional[str]",
            "    API_KEY: list[str]",
            "    API_KEY: Any",
            "    API_KEY: float",
            "    API_KEY: dict",
            "    PASSWORD: Mapped[str]",
            "  API_KEY: number",
            "  API_KEY: boolean",
            "  API_KEY: process.env.API_KEY!,",
            "  API_KEY: z.string(),",
        ):
            with self.subTest(text=text):
                self.assert_kept(text)
        # A value that only starts like an alias or ends like a property.
        for text in ("  DB_PASSWORD: *x9!Qs#2", "  DB_PASSWORD: pa%ss,"):
            with self.subTest(text=text):
                redacted = redact_value(text)
                self.assertEqual(redacted, "  DB_PASSWORD: " + self.MARKER)
                self.assertEqual(redact_value(redacted), redacted)

    def test_long_names(self):
        self.assert_redacted("A" * 122 + "_TOKEN=hunter2")
        self.assert_kept("A" * 123 + "_TOKEN=hunter2")

    def test_names_that_are_not_secrets_are_kept(self):
        for text in (
            "TOKEN_COUNT=5",
            "PASSWORD_MIN_LENGTH=12",
            "MAX_TOKENS=4096",
            "TOKENIZER=bpe",
            "AUTHOR=jane",
            "PWD=/home/user",
            "OLDPWD=/home/user",
            "SSH_ASKPASS=/usr/bin/ssh-askpass",
            "POSTGRES_PASSWORD_FILE=/run/secrets/db",
            "PRIMARY_KEY=id",
            "SORT_KEY=name",
            "SESSION_ID=abc",
            "keyId=7",
            # git config --list: the ID of a public key.
            "user.name=Ann\nuser.signingkey=ABCDEF0123456789\ncommit.gpgsign=true",
        ):
            with self.subTest(text=text):
                self.assert_kept(text)

    def test_values_that_are_not_secrets_are_kept(self):
        for text in (
            "TOKEN=",
            'TOKEN=""',
            "TOKEN=$TOKEN",
            'TOKEN="$TOKEN"',
            "TOKEN=${TOKEN}",
            "TOKEN=$(gh auth token) gh pr list",
            'export GH_TOKEN="${GH_TOKEN:-$(gh auth token)}"',
            "export GH_TOKEN=${GH_TOKEN:-$(gh auth token)}",
            "TOKEN=${TOKEN:-}",
            "TOKEN=${TOKEN:-${OTHER}}",
            "TOKEN=${A:-${B:-${C:-${D:-$E}}}}",
            "TOKEN=${TOKEN:?}",
            "TOKEN=${TOKEN?}",
            "TOKEN=${TOKEN:-${OTHER:?}}",
            "TOKEN=${TOKEN:?missing token}",
            'TOKEN="${TOKEN:?TOKEN is required}"',
            'log.debug("API_KEY=%s", key)',
            '"TOKEN=%(token)s SECRET=%r" % args',
            "TOKEN=%d",
            "API_KEY=os.environ['API_KEY']",
            "API_KEY=os.environ.get('API_KEY')",
            'API_KEY=os.getenv("API_KEY")',
            "const TOKEN=process.env.TOKEN",
            'TOKEN="process.env.TOKEN"',
            "TOKEN=`cat token.txt`",
            'TOKEN="`cat token.txt`"',
            "TOKEN=$(cat ~/.token | tr -d '\\n') ./run",
            'TOKEN="$(gh auth token)".',
            "TOKEN=%(token)d",
            "TOKEN=%(a.b)s",
            'export PASSWORD=")',
            "Set API_KEY=<your-key>.",
            "TOKEN=<your-token>",
            "TOKEN=%TOKEN%",
            "TOKEN={{ token }}",
            'f"API_KEY={key}"',
            "GITHUB_TOKEN=${{ secrets.GITHUB_TOKEN }}",
            "GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}",
            "GITHUB_TOKEN: ***",
            "TOKEN=true",
            "TOKEN=0",
            "TOKEN=null",
            "TOKEN=[REDACTED]",
            "TOKEN=[REDACTED:github-token].",
            "Set the TOKEN= variable first.",
            'docker run -e "API_TOKEN=" -e B=1 img',
            "      DB_PASSWORD:  <set to the key 'password' in secret 'db'>  Optional: false",
            "  API_TOKEN: # set in CI",
        ):
            with self.subTest(text=text):
                self.assert_kept(text)

    def test_code_and_prose_are_kept(self):
        for text in (
            "    password = get_password()",
            "conn = connect(host=h, password=password)",
            "    password=password,",
            "     1→    password=pw,",
            "src/db.py:12:    password=password,",
            "f(password=pw)",
            "if TOKEN==x",
            "TOKEN==abc",
            "${TOKEN=default}",
            # A quote after the "=" closes a string that opened before it.
            'print("export TOKEN=" + token)',
            'TOKEN=" + hunter2',
            'cmd = "--env=API_TOKEN=" + token',
            '"PATH=/bin\\nAPI_KEY=" + key + "\\n"',
            '{"cmd": "export API_TOKEN=", "next": "x"}',
            "SECRET_KEY: str",
            "    API_KEY: string;",
            "  API_KEY: process.env.API_KEY,",
            "the password: is stored in vault",
            "PASSWORD: is stored in vault",
            "| DB_PASSWORD | hunter2 |",
            "grep -n password: config.yml",
            # A "-" in a line is not a diff marker.
            "x -API_TOKEN=hunter2",
            "a b -password=hunter2",
            "     2\tx -API_TOKEN=hunter2",
            "a\\u2192password=hunter2",
        ):
            with self.subTest(text=text):
                self.assert_kept(text)


class TestRedactData(unittest.TestCase):
    def test_redact_by_key_name(self):
        data = {"username": "alice", "password": "secret123"}
        result = redact_data(data)
        self.assertEqual(result["username"], "alice")
        self.assertEqual(result["password"], redaction_marker("sensitive"))

    def test_redact_api_key(self):
        data = {"api_key": "sk-abc123def456ghi789jkl012mno345pqr678"}
        result = redact_data(data)
        self.assertEqual(result["api_key"], redaction_marker("sensitive"))

    def test_redact_token_key(self):
        data = {"token": "some-secret-value", "name": "test"}
        result = redact_data(data)
        self.assertEqual(result["token"], redaction_marker("sensitive"))
        self.assertEqual(result["name"], "test")

    def test_redact_nested_dict(self):
        data = {
            "config": {
                "database_url": "postgres://user:pass@host/db",
                "name": "myapp",
            }
        }
        result = redact_data(data)
        self.assertEqual(result["config"]["database_url"], redaction_marker("sensitive"))
        self.assertEqual(result["config"]["name"], "myapp")

    def test_redact_list_values(self):
        data = {
            "headers": [
                {"name": "Authorization", "value": "Bearer sk-abc123def456ghi789jkl012mno345pqr678"},
                {"name": "Content-Type", "value": "application/json"},
            ]
        }
        result = redact_data(data)
        self.assertEqual(result["headers"][1]["value"], "application/json")

    def test_redact_value_by_pattern(self):
        data = {
            "arguments": {
                "url": "postgres://admin:hunter2@db.example.com:5432/prod",
                "query": "SELECT * FROM users",
            }
        }
        result = redact_data(data)
        self.assertEqual(result["arguments"]["url"], redaction_marker("connection-string"))
        self.assertEqual(result["arguments"]["query"], "SELECT * FROM users")

    def test_non_string_values_unchanged(self):
        data = {"count": 42, "enabled": True, "ratio": 3.14}
        result = redact_data(data)
        self.assertEqual(result, data)

    def test_empty_data(self):
        self.assertEqual(redact_data({}), {})
        self.assertEqual(redact_data([]), [])
        self.assertEqual(redact_data("hello"), "hello")

    def test_sensitive_key_case_insensitive(self):
        data = {"Password": "secret", "API_KEY": "key123"}
        # keys are checked lowercase
        result = redact_data(data)
        # "Password" lowered is "password" which is in SENSITIVE_KEYS
        self.assertEqual(result["Password"], redaction_marker("sensitive"))

    def test_aws_env_var_key_names(self):
        data = {"AWS_SECRET_ACCESS_KEY": "secret", "AWS_SESSION_TOKEN": "token"}
        result = redact_data(data)
        self.assertEqual(result["AWS_SECRET_ACCESS_KEY"], redaction_marker("sensitive"))
        self.assertEqual(result["AWS_SESSION_TOKEN"], redaction_marker("sensitive"))

    def test_key_names_that_env_vars_end_in(self):
        for key in (
            "secret_key", "secretKey", "SECRET_KEY", "access_key", "session_key",
            "master_key", "encryption_key", "signing_key", "secret_key_base",
        ):
            with self.subTest(key=key):
                result = redact_data({key: "hunter2"})
                self.assertEqual(result[key], redaction_marker("sensitive"))

    def test_camel_case_key_names(self):
        for key in (
            "clientSecret", "ClientSecret", "accessToken", "refreshToken",
            "authToken", "apiKey", "privateKey", "connectionString",
            "databaseUrl", "awsSecretAccessKey", "CLIENT-SECRET",
        ):
            with self.subTest(key=key):
                result = redact_data({"input": {key: "hunter2"}})
                self.assertEqual(result["input"][key], redaction_marker("sensitive"))

    def test_aws_credentials_answer(self):
        data = {
            "Expiration": "2026-12-24T12:00:00Z",
            "accessKeyId": "x", "secretAccessKey": "y", "sessionToken": "z",
            "secret_access_key": "y", "SessionToken": "z",
        }
        result = redact_data(data)
        self.assertEqual(result.pop("Expiration"), "2026-12-24T12:00:00Z")
        self.assertEqual(set(result.values()), {redaction_marker("sensitive")})

    def test_api_key_header_and_passphrase(self):
        for key in ("x-api-key", "X-Api-Key", "X-API-KEY", "passphrase", "Passphrase"):
            with self.subTest(key=key):
                result = redact_data({"headers": {key: "hunter2", "Accept": "*/*"}})
                self.assertEqual(
                    result["headers"], {key: redaction_marker("sensitive"), "Accept": "*/*"}
                )

    def test_similar_key_names_are_kept(self):
        data = {
            "maxTokens": "4096", "token_count": "12", "tokenType": "bearer",
            "secretary": "Ann", "keyId": "7", "x-api-key-id": "7", "sessionId": "abc",
        }
        self.assertEqual(redact_data(data), data)

    def test_tool_call_with_secrets(self):
        """Simulate a real tool call event data with secrets."""
        data = {
            "tool_name": "http_request",
            "arguments": {
                "url": "https://api.example.com/data",
                "headers": {
                    "Authorization": "Bearer sk-abc123def456ghi789jkl012mno345pqr678",
                    "Content-Type": "application/json",
                },
                "api_key": "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijkl",
            },
        }
        result = redact_data(data)
        self.assertEqual(result["tool_name"], "http_request")
        self.assertEqual(result["arguments"]["url"], "https://api.example.com/data")
        self.assertIn("[REDACTED:", result["arguments"]["headers"]["Authorization"])
        self.assertEqual(result["arguments"]["api_key"], redaction_marker("sensitive"))

    def test_every_string_under_a_sensitive_key(self):
        data = {
            "password": ["hunter2"],
            "token": {"v": "abc", "n": 3},
            "credentials": [{"user": "a", "keys": ["b"]}, None],
            "other": {"v": "kept"},
        }
        self.assertEqual(redact_data(data), {
            "password": [redaction_marker("sensitive")],
            "token": {"v": redaction_marker("sensitive"), "n": 3},
            "credentials": [
                {"user": redaction_marker("sensitive"), "keys": [redaction_marker("sensitive")]},
                None,
            ],
            "other": {"v": "kept"},
        })

    def test_redact_data_with_status(self):
        data = {"text": "hello sk-abc123def456ghi789jkl012mno345pqr678"}
        result, changed = redact_data_with_status(data)
        self.assertTrue(changed)
        self.assertNotIn("sk-abc123", str(result))


def fake_key(label="RSA PRIVATE KEY", seed=1, size=1190):
    """Return a PEM block of random base64. The RSA default is 1675 characters."""
    text = base64.b64encode(random.Random(seed).randbytes(size)).decode()
    lines = [text[i : i + 64] for i in range(0, len(text), 64)]
    return "\n".join([f"-----BEGIN {label}-----", *lines, f"-----END {label}-----", ""])


def fake_pgp_key(seed=2):
    """Return an armored PGP private key block with a header and a checksum."""
    text = base64.b64encode(random.Random(seed).randbytes(900)).decode()
    lines = [text[i : i + 64] for i in range(0, len(text), 64)]
    return "\n".join([
        "-----BEGIN PGP PRIVATE KEY BLOCK-----",
        "Comment: Alice <alice@example.com>",
        "",
        *lines,
        "=Nm2X",
        "-----END PGP PRIVATE KEY BLOCK-----",
        "",
    ])


KEY_LABELS = (
    "PRIVATE KEY",
    "RSA PRIVATE KEY",
    "EC PRIVATE KEY",
    "DSA PRIVATE KEY",
    "OPENSSH PRIVATE KEY",
    "ENCRYPTED PRIVATE KEY",
    "ANY PRIVATE KEY",
    "A B C D E F G H PRIVATE KEY",
)


class TestPrivateKeyBlocks(unittest.TestCase):
    def keys(self):
        for label in KEY_LABELS:
            yield label, fake_key(label)
        yield "PGP PRIVATE KEY BLOCK", fake_pgp_key()

    def test_complete_block_for_each_label(self):
        for label, key in self.keys():
            with self.subTest(label):
                text = "$ cat id\n" + key + "$ ls"
                self.assertEqual(redact_value(text), "$ cat id\n" + KEY_MARKER + "\n$ ls")

    def test_block_cut_before_its_end_line(self):
        for label, key in self.keys():
            with self.subTest(label):
                cut = key[: len(key) // 2].rstrip("\n")
                self.assertEqual(redact_value("$ cat id\n" + cut), "$ cat id\n" + KEY_MARKER)
                self.assertEqual(redact_value(cut + SUFFIX), KEY_MARKER + SUFFIX)

    def test_end_label_may_differ_from_begin_label(self):
        for begin, end in (
            ("RSA PRIVATE KEY", "EC PRIVATE KEY"),
            ("PGP PRIVATE KEY BLOCK", "PRIVATE KEY"),
            ("ENCRYPTED PRIVATE KEY", "PGP PRIVATE KEY BLOCK"),
        ):
            with self.subTest(begin=begin, end=end):
                text = f"-----BEGIN {begin}-----\nMIIE\n-----END {end}-----\nafter"
                self.assertEqual(redact_value(text), KEY_MARKER + "\nafter")

    def test_end_certificate_does_not_close_a_key(self):
        text = (
            "-----BEGIN PRIVATE KEY-----\nMIIE\n-----END CERTIFICATE-----\n"
            "QQ==\n-----END PRIVATE KEY-----\nafter"
        )
        self.assertEqual(redact_value(text), KEY_MARKER + "\nafter")
        text = "-----BEGIN PRIVATE KEY-----\nMIIE\n-----END CERTIFICATE-----\nafter"
        self.assertEqual(
            redact_value(text), KEY_MARKER + "\n-----END CERTIFICATE-----\nafter"
        )

    def test_nested_begin_gives_two_markers(self):
        text = (
            "-----BEGIN RSA PRIVATE KEY-----\nAAAA\n"
            "-----BEGIN RSA PRIVATE KEY-----\nBBBB\n-----END RSA PRIVATE KEY-----\nafter"
        )
        self.assertEqual(redact_value(text), KEY_MARKER + "\n" + KEY_MARKER + "\nafter")

    def test_text_before_a_nested_begin_stays_visible(self):
        text = (
            "-----BEGIN RSA PRIVATE KEY-----\nAAAA\n$ echo done\n"
            "-----BEGIN RSA PRIVATE KEY-----\nBBBB\n-----END RSA PRIVATE KEY-----"
        )
        self.assertEqual(redact_value(text), KEY_MARKER + "\n$ echo done\n" + KEY_MARKER)


class TestCutPrivateKeyBody(unittest.TestCase):
    """A key with no END line is redacted from BEGIN to the end of its body."""

    BEGIN = "-----BEGIN PRIVATE KEY-----"

    def test_lone_begin_line(self):
        self.assertEqual(redact_value(self.BEGIN), KEY_MARKER)
        self.assertEqual(redact_value("x " + self.BEGIN + "\n"), "x " + KEY_MARKER + "\n")

    def test_each_line_break_form(self):
        # A real break, JSON-escaped breaks, and breaks escaped twice.
        for brk in ("\n", "\r\n", "\\n", "\\r\\n", "\\\\n", "\\\\r\\\\n"):
            with self.subTest(brk=brk):
                text = self.BEGIN + brk + "MIIE" + brk + "QQ==" + brk + "$ next"
                self.assertEqual(redact_value(text), KEY_MARKER + brk + "$ next")

    def test_single_space_separator(self):
        # echo $KEY prints the key on one line with single spaces.
        key = fake_key().replace("\n", " ")
        self.assertEqual(redact_value("$ echo " + key), "$ echo " + KEY_MARKER + " ")
        self.assertEqual(redact_value("$ echo " + key[:1000]), "$ echo " + KEY_MARKER)
        self.assertEqual(redact_value(self.BEGIN + " MIIE QQ==  next"), KEY_MARKER + "  next")

    def test_header_lines(self):
        for header in (
            "Proc-Type: 4,ENCRYPTED",
            "DEK-Info: AES-256-CBC,3F17F5316E2BAC89",
            "Version: GnuPG v2",
            "Comment: alice@example.com",
        ):
            with self.subTest(header):
                text = self.BEGIN + "\n" + header + "\n\nMIIE\nQQ==\n$ next"
                self.assertEqual(redact_value(text), KEY_MARKER + "\n$ next")

    def test_header_keeps_a_backslash_that_is_not_a_line_break(self):
        text = self.BEGIN + "\\nComment: C:\\keys\\id_rsa\\nMIIE\\n$ next"
        self.assertEqual(redact_value(text), KEY_MARKER + "\\n$ next")

    def test_blank_lines_and_indentation(self):
        text = "  " + self.BEGIN + "\n\n  MIIE\n\t QQ==\n\n  $ next"
        self.assertEqual(redact_value(text), "  " + KEY_MARKER + "\n\n  $ next")

    def test_long_runs_of_blank_lines(self):
        for brk in ("\n", "\\n"):
            with self.subTest(brk=brk):
                text = self.BEGIN + brk + "MIIE" + brk * 100 + "QQ==" + brk + "$ next"
                self.assertEqual(redact_value(text), KEY_MARKER + brk + "$ next")

    def test_long_body(self):
        text = self.BEGIN + "\n" + "\n".join(["A" * 64] * 300) + "\n$ next"
        self.assertEqual(redact_value(text), KEY_MARKER + "\n$ next")

    def test_body_ends_at_the_first_other_character(self):
        text = self.BEGIN + "\nMIIE\nthe rest of the key was cut, see notes"
        self.assertEqual(redact_value(text), KEY_MARKER + ", see notes")

    def test_key_in_json_text(self):
        once = json.dumps({"private_key": fake_key("PRIVATE KEY")[:900]})
        self.assertEqual(redact_value(once), '{"private_key": "' + KEY_MARKER + '"}')
        twice = json.dumps(once)
        self.assertEqual(
            redact_value(twice), '"{\\"private_key\\": \\"' + KEY_MARKER + '\\"}"'
        )


def numbered(text, sep="\t"):
    """Number lines as cat -n (a tab) or Claude Code (an arrow) prints them."""
    return "\n".join(f"{i:6}{sep}{line}" for i, line in enumerate(text.split("\n"), 1))


class TestNumberedPrivateKey(unittest.TestCase):
    """Keys in file views that start each line with its number."""

    def test_cut_key_body_is_redacted(self):
        key = fake_key().rstrip("\n")
        cut = "\n".join(key.split("\n")[:10])
        for sep in ("\t", "\u2192"):
            with self.subTest(sep=sep):
                text = numbered(cut, sep)
                self.assertEqual(redact_value(text), f"     1{sep}" + KEY_MARKER)
                self.assertEqual(
                    redact_value(text + f"\n    11{sep}$ next"),
                    f"     1{sep}" + KEY_MARKER + f"\n    11{sep}$ next",
                )

    def test_cut_key_in_json_text(self):
        cut = "\n".join(fake_key().split("\n")[:10])
        for sep in ("\t", "\u2192"):
            with self.subTest(sep=sep):
                text = json.dumps({"output": numbered(cut, sep)})
                start = json.dumps(f"     1{sep}")[1:-1]
                self.assertEqual(redact_value(text), '{"output": "' + start + KEY_MARKER + '"}')

    def test_full_key_is_redacted(self):
        for sep in ("\t", "\u2192"):
            with self.subTest(sep=sep):
                text = numbered(fake_key().rstrip("\n"), sep)
                self.assertEqual(redact_value(text), f"     1{sep}" + KEY_MARKER)


class TestKeyTail(unittest.TestCase):
    """Body lines that end in an END line with no BEGIN line, as from tail."""

    def tail(self, label="RSA PRIVATE KEY", lines=5):
        return "\n".join(fake_key(label).rstrip("\n").split("\n")[-lines:])

    def test_tail_of_a_key_file(self):
        for label in KEY_LABELS:
            with self.subTest(label):
                text = "$ tail -5 id\n" + self.tail(label) + "\n$ ls"
                self.assertEqual(redact_value(text), "$ tail -5 id\n" + KEY_MARKER + "\n$ ls")

    def test_numbered_tail(self):
        for sep in ("\t", "\u2192"):
            with self.subTest(sep=sep):
                self.assertEqual(redact_value(numbered(self.tail(), sep)), f"     1{sep}" + KEY_MARKER)

    def test_each_line_break_form(self):
        for brk in ("\n", "\r\n", "\\n", "\\r\\n", "\\\\n", "\\\\r\\\\n"):
            with self.subTest(brk=brk):
                text = "$ x" + brk + self.tail().replace("\n", brk) + brk + "$ next"
                self.assertEqual(redact_value(text), "$ x" + brk + KEY_MARKER + brk + "$ next")

    def test_runs_of_blank_lines_in_a_tail(self):
        # A run of empty lines is skipped in one step, with the same result.
        first, *rest = self.tail().split("\n")
        for gap in (2, 3, 100, 5_000):
            body = first + "\n" * gap + "\n".join(rest)
            for above in ("$ x", "$ x\r", ""):
                with self.subTest(gap=gap, above=above):
                    text = above + "\n" * gap + body
                    self.assertEqual(redact_value(text), above + "\n" * gap + KEY_MARKER)

    def test_tail_in_json_text(self):
        once = json.dumps({"stdout": self.tail()})
        self.assertEqual(redact_value(once), '{"stdout": "' + KEY_MARKER + '"}')
        twice = json.dumps(once)
        self.assertEqual(redact_value(twice), '"{\\"stdout\\": \\"' + KEY_MARKER + '\\"}"')

    def test_prose_above_the_body_is_kept(self):
        text = "Here is the end of the key:\n" + self.tail()
        self.assertEqual(redact_value(text), "Here is the end of the key:\n" + KEY_MARKER)

    def test_end_line_alone_or_after_prose_is_kept(self):
        for text in (
            "-----END RSA PRIVATE KEY-----",
            "the file ends with\n-----END RSA PRIVATE KEY-----",
            "AAAA -----END RSA PRIVATE KEY-----",
            "Proc-Type: 4,ENCRYPTED\n-----END RSA PRIVATE KEY-----",
        ):
            with self.subTest(text=text):
                self.assertEqual(redact_value(text), text)
                self.assertFalse(_contains_secret(text))

    def test_certificates_and_public_keys_are_kept(self):
        body = "\n".join(self.tail().split("\n")[:-1])
        for label in ("CERTIFICATE", "PUBLIC KEY", "RSA PUBLIC KEY"):
            with self.subTest(label):
                text = body + f"\n-----END {label}-----"
                self.assertEqual(redact_value(text), text)
                self.assertFalse(_contains_secret(text))

    def test_redact_data_flags_a_tail(self):
        result, changed = redact_data_with_status({"output": self.tail() + "\n"})
        self.assertTrue(changed)
        self.assertEqual(result, {"output": KEY_MARKER + "\n"})


class TestTokenPrefixes(unittest.TestCase):
    def test_openai_project_service_admin_and_none_keys(self):
        marker = redaction_marker("openai-key")
        for prefix in ("sk-proj-", "sk-svcacct-", "sk-admin-", "sk-None-"):
            with self.subTest(prefix):
                text = "OPENAI_API_KEY=" + prefix + "Ab_9-" * 8 + "\n"
                self.assertEqual(redact_value(text), "OPENAI_API_KEY=" + marker + "\n")

    def test_openai_prefix_inside_a_word_is_kept(self):
        for text in ("risk-admin-panel-configuration-file", "disk-proj-backup-volume-snapshots"):
            with self.subTest(text):
                self.assertEqual(redact_value(text), text)

    def test_github_token_prefixes(self):
        marker = redaction_marker("github-token")
        for prefix in ("ghp_", "gho_", "ghu_", "ghs_", "ghr_"):
            with self.subTest(prefix):
                text = "GH_TOKEN=" + prefix + "A1b2" * 9
                self.assertEqual(redact_value(text), "GH_TOKEN=" + marker)

    def test_anthropic_key_with_an_underscore(self):
        marker = redaction_marker("anthropic-key")
        early = "sk-ant-api03_" + "Ab9" * 10
        late = "sk-ant-api03-" + "Ab9" * 10 + "_" + "Cd8" * 6
        for name, token in (("early", early), ("late", late)):
            with self.subTest(name):
                self.assertEqual(redact_value("key: " + token + "."), "key: " + marker + ".")

    def test_anthropic_key_inside_a_word(self):
        token = "sk-ant-api03-" + "Ab9" * 10
        self.assertEqual(redact_value("x" + token), "x" + redaction_marker("anthropic-key"))


# Fake keys, built in parts so no full key appears in the source.
STRIPE_BODY = "A1b2" * 6
GOOGLE_KEY = "AI" + "za" + "Sy" + "B-_c" * 8 + "Q"
GITLAB_BODY = "Ab_-" * 7
NPM_KEY = "npm" + "_" + "A1b2" * 9
HF_KEY = "hf" + "_" + "A1b2" * 8
SLACK_APP_TOKEN = "xapp" + "-1-A0123456789-1234567890123-" + "a1b2" * 16
SLACK_WORKFLOW_TOKEN = "xwfp" + "-1-" + "Ab12" * 10
SLACK_REFRESH_TOKEN = "xoxe" + "-1-" + "Ab12" * 30


class TestProviderKeys(unittest.TestCase):
    def assert_redacted(self, text, expected):
        self.assertEqual(redact_value(text), expected)
        self.assertTrue(_contains_secret(text))

    def assert_kept(self, text):
        self.assertEqual(redact_value(text), text)
        self.assertFalse(_contains_secret(text))

    def test_stripe_secret_and_restricted_keys(self):
        marker = redaction_marker("stripe-key")
        for prefix in ("sk_", "rk_"):
            for mode in ("live_", "test_"):
                for body in (STRIPE_BODY, "A1b2" * 25):
                    with self.subTest(prefix + mode, length=len(body)):
                        text = "STRIPE_SECRET_KEY=" + prefix + mode + body + "\n"
                        self.assert_redacted(text, "STRIPE_SECRET_KEY=" + marker + "\n")

    def test_stripe_publishable_keys_are_kept(self):
        for mode in ("live_", "test_"):
            with self.subTest(mode):
                self.assert_kept("STRIPE_PUBLISHABLE_KEY=" + "pk_" + mode + STRIPE_BODY)

    def test_stripe_organization_keys(self):
        marker = redaction_marker("stripe-key")
        for mode in ("", "live_", "test_"):
            with self.subTest(mode=mode):
                text = "STRIPE_ORG_KEY=" + "sk_" + "org_" + mode + STRIPE_BODY + "\n"
                self.assert_redacted(text, "STRIPE_ORG_KEY=" + marker + "\n")

    def test_stripe_organization_near_misses_are_kept(self):
        cases = (
            "sk_" + "org_settings_page_controller_name",
            "sk_" + "org_" + "A1b2" * 5 + "Q23",
            "sk_" + "org_" + "live_" + "A1b2" * 5 + "Q23",
            "ask_" + "org_" + STRIPE_BODY,
        )
        for text in cases:
            with self.subTest(text):
                self.assert_kept(text)

    def test_stripe_webhook_secret(self):
        text = "endpoint secret: " + "wh" + "sec_" + "A1b2" * 8
        self.assert_redacted(text, "endpoint secret: " + redaction_marker("stripe-webhook-secret"))

    def test_stripe_webhook_secret_in_base64_leaves_no_tail(self):
        marker = redaction_marker("stripe-webhook-secret")
        bodies = {
            "padded tail": "A1b2" * 8 + "+/aB=",
            "two pad characters": "A1b2" * 8 + "+/aB==",
            "early plus and slash": "A1b2+/" * 6,
        }
        for name, body in bodies.items():
            with self.subTest(name):
                text = "secret: " + "wh" + "sec_" + body + " end"
                self.assert_redacted(text, "secret: " + marker + " end")

    def test_google_api_key(self):
        self.assertEqual(len(GOOGLE_KEY), 39)
        marker = redaction_marker("google-api-key")
        self.assert_redacted("https://maps.example/api?key=" + GOOGLE_KEY + "&q=1",
                             "https://maps.example/api?key=" + marker + "&q=1")

    def test_gitlab_token_formats(self):
        marker = redaction_marker("gitlab-token")
        prefix = "gl" + "pat-"
        cases = {
            "legacy": prefix + "Ab_-" * 5,
            "routable": prefix + GITLAB_BODY + ".x1" + "abcdefg",
            "versioned": prefix + GITLAB_BODY + ".01.x1" + "abcdefg",
        }
        for name, token in cases.items():
            with self.subTest(name):
                self.assert_redacted("token " + token + ".", "token " + marker + ".")
        with self.subTest("instance prefix"):
            self.assert_redacted("acme-" + cases["legacy"], "acme-" + marker)

    def test_gitlab_token_types(self):
        marker = redaction_marker("gitlab-token")
        routable = GITLAB_BODY + ".01.x1" + "abcdefg"
        jwt = "eyJ" + "a1B2c3D4e5" + ".eyJ" + "f6G7h8I9j0" + "." + "K1l2M3n4O5p6Q7r8S9t0"
        cases = {
            "pipeline trigger": ("ptt", "A1b2" * 10),
            "deploy": ("dt", "Ab_-" * 5),
            "routable deploy": ("dt", routable),
            "runner": ("rt", "t1_" + "Ab_-" * 5),
            "routable runner": ("rt", routable),
            "runner, rtr": ("rtr", "Ab_-" * 5),
            "runner controller": ("rct", "Ab_-" * 5),
            "CI/CD job": ("cbt", "64_" + "Ab_-" * 5),
            "CI/CD job JWT": ("cbt", jwt),
            "feed": ("ft", "Ab_-" * 5),
            "path-dependent feed": ("ft", "0123456789abcdef" * 4 + "-42"),
            "incoming email": ("imt", "a1b2c3" * 4),
            "Kubernetes agent": ("agent", "Ab_-" * 12 + "Q7"),
            "routable Kubernetes agent": ("agent", routable),
            "OAuth application secret": ("oas", "Ab_-" * 16),
            "SCIM": ("soat", "Ab_-" * 5),
            "feature flags client": ("ffct", "Ab_-" * 5),
            "workspace": ("wt", routable),
        }
        for name, (kind, body) in cases.items():
            with self.subTest(name):
                token = "gl" + kind + "-" + body
                self.assert_redacted("token " + token + ".", "token " + marker + ".")
        with self.subTest("instance prefix"):
            self.assert_redacted("acme-" + "gl" + "rt-" + GITLAB_BODY, "acme-" + marker)

    def test_gitlab_routable_token_before_a_hyphen(self):
        token = "gl" + "pat-" + GITLAB_BODY + ".01.x1" + "abcdefg"
        self.assert_redacted(token + "-backup", redaction_marker("gitlab-token") + "-backup")

    def test_gitlab_near_misses_are_kept(self):
        cases = [
            "x" + "gl" + "rt-" + GITLAB_BODY,
            "_" + "gl" + "ft-" + GITLAB_BODY,
            "9" + "gl" + "dt-" + GITLAB_BODY,
            "gl" + "ob-pattern-matching-for-the-file-tree",
            "Runner authentication tokens have the prefix " + "gl" + "rt-.",
        ]
        for kind in ("ptt", "dt", "rt", "rct", "cbt", "ft", "imt", "agent", "oas",
                     "soat", "ffct", "wt"):
            cases.append("gl" + kind + "-" + "Ab_-" * 4 + "Q23")
        for text in cases:
            with self.subTest(text):
                self.assert_kept(text)

    def test_long_prefixes_match_after_a_hyphen(self):
        cases = {
            "header": ("x-", "sk_" + "live_" + STRIPE_BODY, "stripe-key"),
            "flag": ("--", "sk_" + "test_" + STRIPE_BODY, "stripe-key"),
            "removed diff line": ("-", "rk_" + "live_" + STRIPE_BODY, "stripe-key"),
            "joined to a word": ("key-", "sk_" + "live_" + STRIPE_BODY, "stripe-key"),
            "organization key": ("x-", "sk_" + "org_" + STRIPE_BODY, "stripe-key"),
            "webhook secret": ("-", "wh" + "sec_" + "A1b2" * 8, "stripe-webhook-secret"),
        }
        for name, (lead, token, kind) in cases.items():
            with self.subTest(name):
                self.assert_redacted(lead + token, lead + redaction_marker(kind))

    def test_short_prefixes_after_a_hyphen_are_kept(self):
        # A "-" can sit inside a base64url body such as a JWT, so the short
        # prefixes still need a separator before them.
        cases = (
            "-" + HF_KEY,
            "Llama-2-7b-" + HF_KEY,
            "x-" + NPM_KEY,
            "-" + GOOGLE_KEY,
            "x-" + SLACK_WORKFLOW_TOKEN,
            "x-risk_" + "live_" + STRIPE_BODY,
            "x-disk_" + "test_" + STRIPE_BODY,
            "risk-admin-panel-configuration-file",
        )
        for text in cases:
            with self.subTest(text):
                self.assert_kept(text)

    def test_npm_token(self):
        self.assert_redacted("//registry.npmjs.org/:_authToken=" + NPM_KEY,
                             "//registry.npmjs.org/:_authToken=" + redaction_marker("npm-token"))

    def test_docker_token(self):
        marker = redaction_marker("docker-token")
        pat = "dckr" + "_pat_" + "A1b2_-" * 4 + "xyz"
        oat = "dckr" + "_oat_" + "A1b2" * 8
        self.assert_redacted("docker login -u me -p " + pat, "docker login -u me -p " + marker)
        self.assert_redacted("DOCKER_TOKEN=" + oat, "DOCKER_TOKEN=" + marker)
        self.assert_redacted("-" + pat, "-" + marker)

    def test_huggingface_token(self):
        marker = redaction_marker("huggingface-token")
        self.assert_redacted("HF_TOKEN=" + HF_KEY, "HF_TOKEN=" + marker)
        self.assert_redacted("Bearer " + HF_KEY, "Bearer " + marker)

    def test_vault_token(self):
        marker = redaction_marker("vault-token")
        for prefix, reps in (("s.", 16), ("b.", 24), ("r.", 4)):
            with self.subTest(prefix):
                token = "hv" + prefix + "A1b2_-" * reps
                self.assert_redacted("VAULT_TOKEN=" + token, "VAULT_TOKEN=" + marker)

    def test_pypi_token(self):
        marker = redaction_marker("pypi-token")
        for header in ("AgEIcHlwaS5vcmc", "AgENdGVzdC5weXBpLm9yZw"):
            token = "pypi" + "-" + header + "A1b2_-" * 15
            with self.subTest(header):
                self.assert_redacted("TWINE_PASSWORD=" + token, "TWINE_PASSWORD=" + marker)
        self.assert_redacted("pypi" + "-AgE" + "A1b2_" * 10, marker)
        self.assert_redacted("-pypi" + "-AgE" + "A1b2_" * 10, "-" + marker)

    def test_sendgrid_key(self):
        marker = redaction_marker("sendgrid-key")
        # Construct test token in pieces to avoid triggering secret scanners.
        token = "SG" + "." + "A1b2_-C3d4_-E5f6_-G7h8" + "." + "aB1_-" * 8 + "xyz"
        self.assert_redacted("SENDGRID_API_KEY=" + token, "SENDGRID_API_KEY=" + marker)
        self.assert_redacted("Bearer " + token, "Bearer " + marker)

    def test_prefix_inside_a_longer_identifier_is_kept(self):
        cases = (
            "risk_" + "live_" + STRIPE_BODY,
            "task_" + "test_" + STRIPE_BODY,
            "disk_" + "live_" + STRIPE_BODY,
            "work_" + "test_" + STRIPE_BODY,
            "x" + "wh" + "sec_" + "A1b2" * 8,
            "x" + GOOGLE_KEY,
            "x" + "gl" + "pat-" + "Ab_-" * 5,
            "x" + NPM_KEY,
            "x" + "dckr" + "_pat_" + "A1b2_-" * 4 + "xyz",
            "x" + "dckr" + "_oat_" + "A1b2" * 8,
            "a" + HF_KEY,
            "a" + "AS" + "IA" + "IOSFODNN7EXAMPLE",
            "a" + "hv" + "s." + "A1b2_-" * 16,
            "a" + SLACK_WORKFLOW_TOKEN,
            "a" + "xapp" + "-1-" + "Ab12" * 10,
            "a" + SLACK_REFRESH_TOKEN,
            "xpypi" + "-AgE" + "A1b2_" * 10,
            "pypi-release-notes",
            "a" + "SG" + "." + "A1b2_-C3d4_-E5f6_-G7h8" + "." + "aB1_-" * 8 + "xyz",
            "x-" + "SG" + "." + "A1b2_-C3d4_-E5f6_-G7h8" + "." + "aB1_-" * 8 + "xyz",
        )
        for text in cases:
            with self.subTest(text):
                self.assert_kept(text)

    def test_wrong_lengths_are_kept(self):
        cases = {
            "stripe 23": "sk_" + "live_" + "A1b2" * 5 + "Q23",
            "webhook 31": "wh" + "sec_" + "A1b2" * 7 + "Q2Z",
            "base64 webhook 31": "wh" + "sec_" + "A1b2+/" * 5 + "Q",
            "google 34": GOOGLE_KEY[:-1],
            "google 36": GOOGLE_KEY + "Z",
            "gitlab 19": "gl" + "pat-" + "Ab_-" * 4 + "Q23",
            "npm 35": NPM_KEY[:-1],
            "npm 37": NPM_KEY + "Z",
            "docker pat 26": "dckr" + "_pat_" + "A1b2_-" * 4 + "xy",
            "docker pat 28": "dckr" + "_pat_" + "A1b2_-" * 4 + "xyzZ",
            "docker oat 31": "dckr" + "_oat_" + "A1b2" * 7 + "A1b",
            "docker oat 33": "dckr" + "_oat_" + "A1b2" * 8 + "Z",
            "huggingface 29": HF_KEY[:-3],
            "aws temp 15": "AS" + "IA" + "IOSFODNN7EXAMPL",
            "vault 23": "hv" + "s." + "A1b2" * 5 + "Q23",
            "slack app-level 19": "xapp" + "-1-" + "Ab12" * 4 + "Q23",
            "slack workflow 19": "xwfp" + "-" + "Ab12" * 4 + "Q23",
            "slack refresh 19": "xoxe" + "-1-" + "Ab12" * 4 + "Q23",
            "pypi 49": "pypi" + "-AgE" + "A1b2_" * 9 + "A1b2",
            "sendgrid short id": "SG" + "." + "A" * 21 + "." + "B" * 43,
            "sendgrid short secret": "SG" + "." + "A" * 22 + "." + "B" * 42,
            "sendgrid extra char": "SG" + "." + "A" * 22 + "." + "B" * 44,
        }
        for name, text in cases.items():
            with self.subTest(name):
                self.assert_kept(text)

    def test_generic_patterns_do_not_cut_a_provider_key(self):
        # sk-, key- and token- have no left boundary and would match inside
        # these bodies if they ran first.
        cases = {
            "google-api-key": "AI" + "za" + "Sy" + "key-" + "A1b2" * 7 + "Q",
            "gitlab-token": "gl" + "pat-" + "sk-" + "A1b2" * 6,
            "pypi-token": "pypi" + "-AgE" + "key-" + "A1b2" * 15,
        }
        for kind, token in cases.items():
            with self.subTest(kind):
                self.assertEqual(redact_value(token), redaction_marker(kind))

    def test_redact_data_by_pattern_under_any_key(self):
        stripe = "sk_" + "live_" + STRIPE_BODY
        data = {"output": [stripe, {"log": "using " + GOOGLE_KEY}], "count": 2}
        self.assertEqual(redact_data(data), {
            "output": [
                redaction_marker("stripe-key"),
                {"log": "using " + redaction_marker("google-api-key")},
            ],
            "count": 2,
        })


# Main's patterns before this change. On the inputs main handled, the new
# patterns must give the same result.
MAIN_PRIVATE_KEY = re.compile(
    r"-----BEGIN (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----"
    r"[\s\S]*?"
    r"-----END (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----"
)
MAIN_KEY_BEGIN = re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----")
MAIN_KEY_END = re.compile(r"-----END (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----")
MAIN_KEY_LABELS = {
    "PRIVATE KEY",
    "RSA PRIVATE KEY",
    "EC PRIVATE KEY",
    "DSA PRIVATE KEY",
    "OPENSSH PRIVATE KEY",
}
ANY_KEY_LABEL = re.compile(
    r"(?=-----(?:BEGIN|END) (PGP PRIVATE KEY BLOCK|(?:[A-Z0-9]+ ){0,8}PRIVATE KEY)-----)"
)
MAIN_JWT = re.compile(r"eyJ[a-zA-Z0-9_-]{10,}\.eyJ[a-zA-Z0-9_-]{10,}\.[a-zA-Z0-9_-]{10,}")
MAIN_BASIC_AUTH = re.compile(r"\b([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s:@]*:[^/\s@]+)@")
MAIN_TOKENS = {
    "anthropic-key": [r"sk-ant-[a-zA-Z0-9\-]{20,}"],
    "openai-key": [r"sk-[a-zA-Z0-9]{20,}"],
    "github-token": [r"gh[ps]_[a-zA-Z0-9]{36,}", r"github_pat_[a-zA-Z0-9_]{22,}"],
}
HEX_TOKEN = re.compile(r"[0-9a-f]{40,}")
GLUED_GITHUB_TOKENS = re.compile(r"gh[pousr]_[A-Za-z0-9]*gh[pousr]_")

# The body of a key with no END line, as one regex. It needs memory for each
# line, so it only runs on short strings here.
_BREAK = r"(?:\r?\n|\\r\\n|\\n|\\\\r\\\\n|\\\\n)"
_HEADER = (
    r"(?:Proc-Type|DEK-Info|Version|Comment):"
    r"[^\r\n\\]*(?:\\(?!n|r\\n|\\n|\\r\\\\n)[^\r\n\\]*)*"
)
_BASE64 = r"[A-Za-z0-9+/=]"
_NUMBER = r"[0-9]+(?:\t|\\t|\\\\t|\u2192|\\u2192|\\\\u2192)"
KEY_BODY = re.compile(
    _BASE64 + r"*(?:(?:" + _BREAK + r"[ \t]*(?:" + _NUMBER + r"[ \t]*)?)+"
    r"(?:" + _HEADER + "|(?!" + _NUMBER + ")" + _BASE64 + r"+)"
    r"| " + _BASE64 + r"+)*"
)


def in_main_domain(text):
    """Main's labels only, and each BEGIN has its END before another BEGIN.

    Every END line has a BEGIN line: TestKeyTail covers the rest.
    """
    if any(m.group(1) not in MAIN_KEY_LABELS for m in ANY_KEY_LABEL.finditer(text)):
        return False
    if MAIN_KEY_END.search(MAIN_PRIVATE_KEY.sub("", text)):
        return False
    for begin in MAIN_KEY_BEGIN.finditer(text):
        end = MAIN_KEY_END.search(text, begin.end())
        other = text.find("-----BEGIN ", begin.end())
        if end is None or -1 < other < end.start():
            return False
    return True


def covered(patterns, text):
    """Return the positions that any of the patterns match."""
    positions = set()
    for pattern in patterns:
        for match in pattern.finditer(text):
            positions.update(range(match.start(), match.end()))
    return positions


class TestPatternsMatchMain(unittest.TestCase):
    """Seeded fuzz of the rewritten patterns against main's regexes."""

    def test_jwt(self):
        rng = random.Random(1)
        marker = redaction_marker("jwt")
        ends = (".",) * 7 + ("", " ", "eyJ", "/", "é", "=", "+")
        found = 0
        for _ in range(20000):
            parts = []
            for _ in range(rng.randrange(7)):
                size = rng.choice((0, 1, 9, 10, 10, 11, 13, 13))
                run = "".join(rng.choice("aZ0_-") for _ in range(size))
                if run and rng.random() < 0.3:
                    cut = rng.randrange(len(run))
                    run = run[:cut] + "eyJ" + run[cut:]
                if rng.random() < 0.8:
                    run = "eyJ" + run
                parts.append(run + rng.choice(ends))
            text = "".join(parts)
            if HEX_TOKEN.search(text):
                continue
            expected = MAIN_JWT.sub(marker, text)
            found += expected != text
            self.assertEqual(redact_value(text), expected, repr(text))
            self.assertEqual(_contains_secret(text), expected != text, repr(text))
        self.assertGreater(found, 1000)

    def test_basic_auth(self):
        rng = random.Random(2)
        marker = redaction_marker("basic-auth")
        pieces = (
            "https", "a", "Z", "9", "1", "u", "p", "host", "+", ".", "-", "_", "é", "ß",
            "://", ":", "@", "/", " ", "\n", "x:y@", "://u:p@",
        )
        found = 0
        for _ in range(20000):
            text = "".join(rng.choice(pieces) for _ in range(rng.randrange(16)))
            expected = MAIN_BASIC_AUTH.sub(lambda m: m.group(1) + marker + "@", text)
            found += expected != text
            self.assertEqual(redact_value(text), expected, repr(text))
            self.assertEqual(_contains_secret(text), expected != text, repr(text))
        self.assertGreater(found, 1000)

    def test_private_key(self):
        rng = random.Random(3)
        labels = ("", "RSA ", "EC ", "DSA ", "OPENSSH ")

        def begin():
            return "-----BEGIN " + rng.choice(labels) + "PRIVATE KEY-----"

        def end():
            return "-----END " + rng.choice(labels) + "PRIVATE KEY-----"

        def block():
            return begin() + rng.choice(("\nMII\n", "", "abc", "\\nQQ\\n")) + end()

        pieces = [begin, end, block] + [
            lambda text=text: text
            for text in (
                "MIIE", "\n", "\\n", " ", "x.", "-----", "----", "-", "BEGIN ", "END ",
                "PRIVATE KEY", "-----END CERTIFICATE-----", "-----BEGIN CERTIFICATE-----",
                "Proc-Type: 4,ENCRYPTED\n",
            )
        ]
        found = 0
        for _ in range(20000):
            text = "".join(rng.choice(pieces)() for _ in range(rng.randrange(9)))
            if not in_main_domain(text):
                continue
            expected = MAIN_PRIVATE_KEY.sub(KEY_MARKER, text)
            found += expected != text
            self.assertEqual(redact_value(text), expected, repr(text))
            self.assertEqual(_contains_secret(text), expected != text, repr(text))
        self.assertGreater(found, 1000)

    def test_token_patterns_cover_main(self):
        rng = random.Random(4)
        main = {kind: [re.compile(s) for s in sources] for kind, sources in MAIN_TOKENS.items()}
        new = {kind: [p.pattern for p in SECRET_PATTERNS if p.kind == kind] for kind in main}
        pieces = (
            "sk-", "sk-ant-", "sk-proj-", "sk-svcacct-", "sk-admin-", "sk-None-", "ant-",
            "proj-", "api03", "_", "-", "A", "z", "0", "x" * 10, "x" * 18, "Q" * 36, "gh",
            "ghp_", "gho_", "ghs_", "ghu_", "ghr_", "p_", "github_pat_", "ri", "é", " ", ".",
        )
        found = dict.fromkeys(main, 0)
        for _ in range(30000):
            text = "".join(rng.choice(pieces) for _ in range(rng.randrange(12)))
            # A GitHub token glued to the next one is out of scope. The first
            # match takes the start of the second, as on main.
            if GLUED_GITHUB_TOKENS.search(text):
                continue
            for kind in main:
                before = covered(main[kind], text)
                found[kind] += bool(before)
                self.assertLessEqual(before, covered(new[kind], text), (kind, text))
        for kind, count in found.items():
            self.assertGreater(count, 200, kind)

    def test_cut_key_body_follows_the_rule(self):
        rng = random.Random(5)
        pieces = (
            "A", "b", "9", "+", "/", "=", "MIIE", "n", "r", "\n", "\r\n", "\r", "\\n",
            "\\r\\n", "\\\\n", "\\\\r\\\\n", "\\", "\\\\", " ", "  ", "\t", "\\t", "\u2192",
            "\\u2192", "Proc-Type:",
            "DEK-Info:", "Version:", "Comment:", "Proc-Type", " 4,ENCRYPTED", ",", ":", "-",
            ".", "x y", "é", "\n" * 70, "\\n" * 70, "\n " * 66, "a " * 70,
        )
        for _ in range(15000):
            body = "".join(rng.choice(pieces) for _ in range(rng.randrange(14)))
            expected = KEY_MARKER + body[KEY_BODY.match(body).end() :]
            self.assertEqual(
                redact_value("-----BEGIN PRIVATE KEY-----" + body), expected, repr(body)
            )


class TestPatternCost(unittest.TestCase):
    """Inputs that took quadratic time on main stay fast and small.

    The time guards measure the CPU time of this thread on purpose, so a busy
    machine does not fail them.
    """

    BEGIN = "-----BEGIN PRIVATE KEY-----"
    END = "-----END PRIVATE KEY-----"

    def test_long_inputs_finish_fast(self):
        shapes = {
            "BEGIN lines": "-----BEGIN RSA PRIVATE KEY-----\n" * 10_000,
            "one-line BEGIN run": "-----BEGIN " * 29_000,
            "eyJ run": "eyJ" * 53_000,
            "a. run": "a." * 80_000,
            "a. run, then ://": "a." * 80_000 + "://",
            "label words": "-----BEGIN " + "A " * 160_000,
            "END label words": self.BEGIN + "\n-----END " + "A " * 160_000,
            "blank lines": self.BEGIN + "\n" * 320_000,
            "escaped blank lines": self.BEGIN + "\\n" * 160_000,
            "base64 lines": self.BEGIN + ("\n" + "A" * 64) * 5_000,
            "spaced words": self.BEGIN + "\n" + "a " * 160_000,
            "header backslashes": self.BEGIN + "\nComment: " + "\\x" * 160_000,
            "END lines": "-----END RSA PRIVATE KEY-----\n" * 10_000,
            "base64 lines, then END": ("A" * 64 + "\n") * 5_000 + self.END,
            "escaped base64 lines, then END": ("A" * 64 + "\\n") * 5_000 + self.END,
            "base64 lines between ENDs": ("A" * 64 + "\n" + self.END + "\n") * 5_000,
            "blank lines, then END": "\n" * 320_000 + self.END,
            "escaped blank lines, then END": "\\n" * 160_000 + self.END,
            "long run, then END": "A" * 320_000 + "\n" + self.END,
            "spaced words, then END": "a " * 160_000 + "\n" + self.END,
            "numbered lines, then END": "".join(
                f"{i:6}\tAAAA\n" for i in range(20_000)
            ) + self.END,
        }
        for name, text in shapes.items():
            with self.subTest(name):
                for check in (_contains_secret, redact_value):
                    start = time.thread_time()
                    check(text)
                    self.assertLess(time.thread_time() - start, 1.0, check.__name__)

    def test_provider_key_near_misses_finish_fast(self):
        # About 1 MB each: prefixes with no body, prefixes inside a word, and
        # bodies one character short.
        n = 1_000_000
        shapes = {
            "sk_live_ run": "sk_" + "live_" * (n // 5),
            "risk_live_ words": ("risk_" + "live_" + "a" * 30 + " ") * (n // 41),
            "short Stripe keys": ("sk_" + "live_" + "a" * 23 + " ") * (n // 32),
            "whsec_ run": ("wh" + "sec_") * (n // 6),
            "AIza run": ("AI" + "za") * (n // 4),
            "short Google keys": (" AI" + "za" + "a" * 34) * (n // 39),
            "glpat- run": ("-gl" + "pat-") * (n // 7),
            "short GitLab tokens": ("gl" + "pat-" + "a" * 19 + ".") * (n // 26),
            "GitLab dots": ("gl" + "pat-" + "a" * 20 + ".ab.") * (n // 30),
            "short npm tokens": ("npm" + "_" + "a" * 35 + "_") * (n // 40),
            "xhf_ words": ("xhf" + "_" + "a" * 29) * (n // 33),
            "hf_ run": ("hf" + "_") * (n // 3),
            "ASIA run": ("AS" + "IA") * (n // 4),
            "vault run": ("hv" + "s.") * (n // 4),
            "pypi- run": ("pypi" + "-") * (n // 5),
            "sendgrid run": ("SG" + ".") * (n // 3),
            "short sendgrid keys": ("SG" + "." + "A" * 22 + "." + "B" * 42 + " ") * (n // 70),
            "-sk_live_ run": ("-sk_" + "live_") * (n // 9),
            "-sk_org_ run": ("-sk_" + "org_") * (n // 8),
            "short Stripe org keys": (
                "-sk_" + "org_" + "a" * 10 + "_" + "a" * 23 + " "
            ) * (n // 43),
            "short base64 webhook secrets": ("-wh" + "sec_" + "+/" * 15 + " ") * (n // 38),
            "-gl run": "-gl" * (n // 3),
            "-glrtr- run": ("-gl" + "rtr-") * (n // 7),
            "short GitLab JWTs": (
                "-gl" + "cbt-eyJ" + "a" * 10 + ".eyJ" + "a" * 10 + "." + "a" * 19 + " "
            ) * (n // 55),
            "xapp- run": ("xapp" + "-") * (n // 5),
            "xapp-1- run": (".xapp" + "-1-") * (n // 8),
            "xwfp- run": ("xwfp" + "-") * (n // 5),
            "xoxe run": "xoxe" * (n // 4),
            "xoxe.xapp- run": ("xoxe" + ".xapp-") * (n // 10),
            "short Slack app tokens": ("xapp" + "-1-" + "a" * 19 + " ") * (n // 27),
            "GitLab JWT headers": ("-gl" + "cbt-eyJ" + "a" * 10 + ".") * (n // 21),
            "dckr_pat_ run": ("dckr" + "_pat_") * (n // 9),
            "URL parameters": "://" + "?token&token=" * (n // 13),
            "URL separators": "://" + "?&#;" * (n // 4),
            "URL starts": "://?a" * (n // 5),
            "long URL parameter name": "://?" + "a" * n,
            "open URL braces": "://h" + ";password={" * (n // 11),
            "open URL braces with }}": "://h" + ";a={}}" * (n // 6),
            "open URL braces with text and }}": "://h" + (";a={" + "b" * 40 + "}}") * (n // 46),
            "open URL braces with {": "://h" + ";a={b{{{" * (n // 8),
            "open braces of other URL parameters": "://h" + ";a={" * (n // 4),
            "escaped URL separators": "://" + "\\u0026a" * (n // 7),
            "header options": '-H "token: ' * (n // 11),
            "header options with values": '-H "token: a" ' * (n // 14),
            "header options without a value": '-H "token:' * (n // 10),
            "header option with a long value": '-H "token: ' + "a" * n,
            "header option with spaces": '-H "token:' + " " * n,
            "header option with backslashes": '-H "token: ' + "\\" * n,
            "option letters": "-" + "aaaaaaaaH" * (n // 9),
            "option starts": "-aaaaaaaa " * (n // 10),
            "option spaces": "-H " + " " * n,
            "short Docker tokens": ("-dckr" + "_pat_" + "a" * 26 + " ") * (n // 37),
        }
        for name, text in shapes.items():
            with self.subTest(name):
                for check in (_contains_secret, redact_value):
                    start = time.thread_time()
                    check(text)
                    self.assertLess(time.thread_time() - start, 1.0, check.__name__)

    def test_assignment_near_misses_finish_fast(self):
        # About 1 MB each: candidates that are not assignments, names and
        # leads that run long, and values that hold what ends another.
        n = 1_000_000
        shapes = {
            "= run": "=" * n,
            "== after names": "TOKEN==" * (n // 7),
            "empty assignments": " TOKEN=" * (n // 7),
            "names that end in key": " PRIMARY_KEY=1" * (n // 14),
            "names in a query string": "://?" + "&token=a" * (n // 8),
            "names after semicolons": ";password={" * (n // 11),
            "kept values": "DB_PASSWORD=$X\n" * (n // 15),
            "one long name": " " + "A" * n + "_TOKEN=a",
            "long names": (" " + "A" * 127 + "_TOKEN=a") * (n // 136),
            "lowercase names in a line": " a.token=x" * (n // 10),
            "lowercase names after spaces": ("x" + " " * 120 + "a.token=x") * (n // 130),
            "lead words": "export " * (n // 7),
            "lead flags": "declare" + " -x" * (n // 3),
            "lead words before names": "declare -x a.token=x " * (n // 21),
            "setx run": "setx TOKEN " * (n // 11),
            "setx flags": "setx /M TOKEN " * (n // 14),
            "escaped line breaks": "\\n" * (n // 2),
            "names after escaped line breaks": "\\nTOKEN=x" * (n // 9),
            "removed lines": "\n-TOKEN=x" * (n // 9),
            "numbered lines": "     1\u2192a.token=x\n" * (n // 17),
            "line numbers": "1\u2192" * (n // 2) + "a.token=x",
            "open double quotes": 'TOKEN="' * (n // 7),
            "escaped quotes": 'TOKEN="<' + '\\"' * (n // 2),
            "open JSON quotes": 'TOKEN=\\"' * (n // 8),
            "open single quotes": "TOKEN='" * (n // 7),
            "value escapes": "TOKEN=" + "\\n" * (n // 2),
            "value ampersands": "TOKEN=" + "&a" * (n // 2),
            "value query names": "TOKEN=" + ("&" + "a" * 127) * (n // 128),
            "URL value ampersands": "TOKEN=x://" + "&a=" * (n // 3),
            "mapping names in a line": " A_TOKEN: x" * (n // 11),
            "mapping lines": "\nA_TOKEN: x" * (n // 11),
            "mapping lines with more words": "\nA_TOKEN: x y" * (n // 13),
            "mapping value with spaces": "A_TOKEN: x" + " " * n + "y",
            "mapping indentation": ("\n" + " " * 120 + "A_TOKEN: x") * (n // 131),
            "mapping names after spaces": (" " * 127 + "A_TOKEN: x") * (n // 137),
            ": run": ":" * n,
            "nested parameter defaults": "TOKEN=" + "${a:-" * (n // 5),
            "quoted parameter defaults": 'TOKEN="' + "${a:-" * (n // 5),
            # Each value opens and a space cuts it, so the closing text is
            # looked for later on the line.
            "unclosed placeholders": "TOKEN=<a " * (n // 9),
            "unclosed commands": "TOKEN=$(a " * (n // 10),
            "unclosed templates": "TOKEN={{a " * (n // 10),
            "placeholders closed far on": ("TOKEN=<a " + "b" * 250 + ">") * (n // 260),
            "unclosed placeholder defaults": "TOKEN=${a:-<b " * (n // 14),
            "option prefixes": " --token=x" * (n // 10),
            "system properties": " -Dtoken=x" * (n // 10),
            "option prefixes in code": "(--token=x" * (n // 10),
            "Environment leads": "Environment=a_token=x " * (n // 22),
            # The text inside a command that closes at the end is scanned
            # again, in ranges that nest up to four levels deep.
            "assignments in a command": "TOKEN=$(env A_TOKEN=x " * (n // 22) + ")",
            "nested commands": "TOKEN=$(a TOKEN=<b TOKEN={{c TOKEN=`d " * (n // 39) + "` }} > )",
            "commands closed far on": ("TOKEN=$(a " + "b " * 500 + ")") * (n // 1011),
            "removed lines after line numbers": "\n     2\t-A_TOKEN=x" * (n // 19),
            "escaped arrows": "\\n     5\\u2192A_TOKEN=x" * (n // 25),
            "dashes in a line": " -A_TOKEN=x" * (n // 11),
            "escaped arrows in a line": "a\\u2192a_token=x" * (n // 16),
            # Kept values that nest with no space to cut them: each level of
            # text inside is read again, so without a cap 900 levels read the
            # text 900 times.
            "nested kept values": ("TOKEN=" + "$(:TOKEN=" * 900 + "x" + ")" * 900 + "\n") * (n // 9008),
            "nested kept placeholders": ("TOKEN=" + "<#TOKEN=" * 900 + "x" + ">" * 900 + "\n") * (n // 8108),
            "nested kept defaults": (
                "TOKEN=" + "${a:-$(:TOKEN=" * 900 + "x" + ")}" * 900 + "\n"
            ) * (n // 14408),
            "1200 nested kept values": (
                "TOKEN=" + "$(:TOKEN=" * 1200 + "x" + ")" * 1200 + "\n"
            ) * (n // 12008),
        }
        # The guard is there to catch quadratic time, which on 1 MB takes far
        # longer. The slowest shapes take about 0.25 s on a laptop, and a CI
        # runner can be four times slower, so the limit is 2.0 s.
        for name, text in shapes.items():
            with self.subTest(name):
                for check in (_contains_secret, redact_value):
                    start = time.thread_time()
                    check(text)
                    self.assertLess(time.thread_time() - start, 2.0, check.__name__)

    def test_values_nested_deep_need_little_stack(self):
        # The text inside a kept value is read in a call of its own, one
        # level deeper for each value that nests in it. 1200 levels ran out
        # of stack before the cap (_INSIDE_DEPTH), in found_in, redact_value
        # and redact_data.
        for opening, closing in (
            ("$(:TOKEN=", ")"),
            ("<#TOKEN=", ">"),
            ("${a:-$(:TOKEN=", ")}"),
        ):
            text = "TOKEN=" + opening * 1200 + "x" + closing * 1200
            with self.subTest(opening):
                self.assertFalse(_contains_secret(text))
                self.assertEqual(redact_value(text), text)
                self.assertEqual(redact_data({"output": text}), {"output": text})
                self.assertEqual(redact_data_with_status([text]), ([text], False))

    def test_long_runs_need_little_memory(self):
        # 320K characters each. A regex that keeps state for each word or line
        # needs 25 MB or more here.
        shapes = {
            "label words": "-----BEGIN " + "A " * 160_000,
            "END label words": self.BEGIN + "\n-----END " + "A " * 160_000,
            "blank lines": self.BEGIN + "\n" * 320_000,
            "escaped blank lines": self.BEGIN + "\\n" * 160_000,
            "spaced words": self.BEGIN + "\n" + "a " * 160_000,
            "blank lines, then END": "\n" * 320_000 + self.END,
            "spaced words, then END": "a " * 160_000 + "\n" + self.END,
            "header value": '-H "token: ' + "a" * 320_000,
            "header value with backslashes": '-H "token: ' + "\\" * 320_000,
            "header value without quotes": "-H token:" + "a" * 320_000,
            "assignment value": "TOKEN=" + "a" * 320_000,
            "assignment value with backslashes": "TOKEN=" + "\\a" * 160_000,
            "quoted assignment value": 'TOKEN="' + "a" * 320_000,
            "quoted assignment backslashes": 'TOKEN="' + "\\" * 320_000,
            "JSON-quoted assignment value": 'TOKEN=\\"' + "a" * 320_000,
            "single-quoted assignment value": "TOKEN='" + "a" * 320_000,
            "mapping value": "TOKEN: " + "a" * 320_000,
            "mapping value with spaces": "TOKEN: a" + " " * 320_000,
            "parameter defaults": "TOKEN=" + "${a:-" * 64_000,
            "opened value": "TOKEN=<" + "a" * 320_000,
            "opened value cut by a space": "TOKEN=<a" + " " * 320_000,
            "command closed at the end": "TOKEN=$(a " + "b" * 320_000 + ")",
        }
        for name, text in shapes.items():
            with self.subTest(name):
                tracemalloc.start()
                try:
                    redact_value(text)
                    peak = tracemalloc.get_traced_memory()[1]
                finally:
                    tracemalloc.stop()
                self.assertLess(peak, 8_000_000)


FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "redact", "secret-patterns.json")

# The regexes each pattern's code uses besides its own. Add a new one here, so
# its features are counted.
HELPER_REGEXES = {
    "private-key-block": ("_PEM_FIRST_RUN", "_PEM_STEPS", "_PEM_GAPS", "_PEM_LINE_START"),
    "private-key-tail": ("_PEM_LINE_PREFIX", "_PEM_TAIL_LINE", "_PEM_TAIL_RUN"),
    "basic-auth": ("_WORD_CHAR", "_INNER_SCHEME_START"),
    "url-parameter": (
        "_URL_PARAMETER", "_QUERY_VALUE", "_SEMICOLON_PLAIN", "_SEMICOLON_VALUE", "_MARKER",
    ),
    "header-option": ("_NO_HEADER_SECRET",),
    "env-assignment": (
        "_ASSIGNMENT_LEAD", "_ENV_NAME", "_LINE_PREFIX", "_MAPPING_PREFIX", "_ASSIGNMENT_VALUE",
        "_BARE_RUN", "_JSON_ESCAPE", "_QUERY_SEPARATOR", "_AFTER_STRING", "_NO_ASSIGNMENT_SECRET",
        "_PARAMETER_DEFAULT", "_LINE_END", "_CODE_VALUE", "_OPENED_VALUE", "_AFTER_CLOSER",
    ),
}


# Provider prefixes that secret scanners such as GitHub push protection look
# for, which no case in the fixture may spell out.
SCANNED_PREFIX = re.compile(
    r"-----BEGIN|[rs]k_(?:live|test)_|sk_org_|whsec_|AIza"
    r"|gl(?:pat|ptt|dt|rtr?|rct|cbt|ft|imt|agent|oas|soat|ffct|wt)-"
    r"|npm_|hf_|dckr_|ASIA|AKIA|hv[sbr]\.|xox|xapp-|xwfp-|pypi-AgE|SG\."
    r"|sk-(?:ant|proj|svcacct|admin|None)-|(?<![A-Za-z0-9])sk-[A-Za-z0-9]{8}"
    r"|gh[pousr]_|github_pat_"
)


def regex_features(source):
    """Return the features of a regex that RE2-style engines lack."""
    found = set()

    def walk(node):
        if isinstance(node, sre_parse.SubPattern):
            for op, av in node.data:
                if op in (sre_parse.ASSERT, sre_parse.ASSERT_NOT):
                    found.add("lookahead" if av[0] == 1 else "lookbehind")
                elif op == sre_parse.GROUPREF:
                    found.add("backreference")
                elif op == sre_parse.GROUPREF_EXISTS:
                    found.add("conditional")
                walk(av)
        elif isinstance(node, (list, tuple)):
            for item in node:
                walk(item)

    walk(sre_parse.parse(source))
    return found


class TestSecretPatternFixture(unittest.TestCase):
    """The shared cases in tests/fixtures/redact/ hold for this code.

    Other implementations of the patterns run the same file, so a change to
    a pattern must update it. See tests/fixtures/redact/README.md.
    """

    @classmethod
    def setUpClass(cls):
        with open(FIXTURE, encoding="utf-8") as f:
            cls.raw = f.read()
        cls.fixture = json.loads(cls.raw)
        cls.patterns = {entry["id"]: entry for entry in cls.fixture["patterns"]}
        cls.text_patterns = [e for e in cls.fixture["patterns"] if e["applies_to"] == "text"]

    def test_schema(self):
        fixture = self.fixture
        self.assertEqual(fixture["schema"], "agent-strace-secret-patterns/v1")
        self.assertEqual(fixture["marker_format"].format(marker="jwt"), redaction_marker("jwt"))
        self.assertEqual(len(self.patterns), len(fixture["patterns"]), "pattern ids repeat")
        features = set(fixture["regex_features"]["values"])
        for entry in fixture["patterns"]:
            with self.subTest(entry["id"]):
                self.assertIn(entry["applies_to"], ("text", "data"))
                self.assertIn(entry["confidence"], fixture["confidence_levels"])
                self.assertIn(entry["logic"], fixture["logic"])
                self.assertLessEqual(set(entry["regex_features"]), features)

    def test_patterns_follow_the_code(self):
        self.assertEqual(
            [e["marker"] for e in self.text_patterns], [p.kind for p in SECRET_PATTERNS]
        )
        for order, (entry, secret) in enumerate(zip(self.text_patterns, SECRET_PATTERNS)):
            with self.subTest(entry["id"]):
                self.assertEqual(entry["order"], order)
                self.assertEqual(
                    entry["python_regex"],
                    secret.pattern.pattern,
                    "set python_regex to " + json.dumps(secret.pattern.pattern),
                )
                if type(secret) is not redact_module.SecretPattern:
                    logic = "scanner"
                elif secret.replace is not None:
                    logic = "per-match"
                else:
                    logic = "substitute"
                self.assertEqual(entry["logic"], logic)
        self.assertEqual(self.fixture["sensitive_keys"]["names"], sorted(SENSITIVE_KEYS))
        self.assertEqual(self.patterns["sensitive-key"]["applies_to"], "data")

    def test_regex_features_follow_the_code(self):
        for entry, secret in zip(self.text_patterns, SECRET_PATTERNS):
            regexes = [secret.pattern.pattern] + [
                getattr(redact_module, name).pattern for name in HELPER_REGEXES.get(entry["id"], ())
            ]
            found = set().union(*map(regex_features, regexes))
            with self.subTest(entry["id"]):
                self.assertEqual(entry["regex_features"], sorted(found))

    def test_every_helper_regex_is_listed(self):
        listed = {name for names in HELPER_REGEXES.values() for name in names}
        own = {id(secret.pattern) for secret in SECRET_PATTERNS}
        for name, value in vars(redact_module).items():
            if isinstance(value, re.Pattern) and id(value) not in own:
                with self.subTest(name):
                    self.assertIn(name, listed, "add it to HELPER_REGEXES")

    def test_text_cases(self):
        for case in self.fixture["text_cases"]:
            with self.subTest(case["id"]):
                self.assertEqual(redact_value(case["input"]), case["output"])
                self.assertEqual(_contains_secret(case["input"]), case["redacted"])

    def test_data_cases(self):
        for case in self.fixture["data_cases"]:
            with self.subTest(case["id"]):
                self.assertEqual(redact_data(case["input"]), case["output"])

    def test_each_pattern_has_cases_both_ways(self):
        cases = self.fixture["text_cases"] + self.fixture["data_cases"]
        ids = [case["id"] for case in cases]
        self.assertEqual(len(ids), len(set(ids)), "case ids repeat")
        seen = {(case["pattern"], case["redacted"]) for case in cases}
        for pattern in self.patterns:
            with self.subTest(pattern):
                self.assertIn((pattern, True), seen, "no case is redacted")
                self.assertIn((pattern, False), seen, "no case is kept")
        for case in cases:
            with self.subTest(case["id"]):
                entry = self.patterns[case["pattern"]]
                self.assertEqual(case["redacted"], case["output"] != case["input"])
                if case["redacted"]:
                    output = json.dumps(case["output"])
                    self.assertIn(redaction_marker(entry["marker"]), output)

    def test_file_spells_out_no_provider_key(self):
        # Secret scanners would flag the file. Spell one character of the
        # prefix as a JSON \u escape instead, as in "-----\u0042EGIN". A
        # scanner's rules differ from these patterns, so the cases escape
        # every prefix it looks for, in kept cases too.
        for entry, secret in zip(self.text_patterns, SECRET_PATTERNS):
            if entry["confidence"] == "high":
                with self.subTest(entry["id"]):
                    self.assertFalse(secret.found_in(self.raw))
        cases = self.raw[self.raw.index('"text_cases"') :]
        found = SCANNED_PREFIX.search(cases)
        self.assertIsNone(found, found and cases[found.start() - 40 : found.end() + 40])


if __name__ == "__main__":
    unittest.main()
