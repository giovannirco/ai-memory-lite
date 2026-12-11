from __future__ import annotations

import time
import unittest

from aiml.config import RedactPattern
from aiml.redact import (
    BUILTIN_PATTERNS,
    SCRUB_GUARD_CHARS,
    SCRUB_WINDOW_FACTOR,
    TRUNCATION_MARKER,
    Finding,
    Redactor,
    redact_and_cap,
    truncate_utf8,
)

TOKEN = "ghp_FAKEfakeFAKEfakeFAKEfake012345678"

MORE_SECRETS = (
    ("gitlab_token", "clone with glpat-FAKEfakeFAKEfake0123_-ab end", "FAKEfake"),
    ("huggingface_token", "HF hf_FAKEfakeFAKEfakeFAKEfake0123456789 end", "FAKEfake"),
    ("npm_token", "npm npm_FAKEfakeFAKEfakeFAKEfake0123456789ab end", "FAKEfake"),
    ("pypi_token", "upload pypi-AgEIcHlwaS5vcmcFAKEfakeFAKEfakeFAKEfakeFAKEfakeFAKEfakeFAKE012 end", "FAKEfake"),
    ("atlassian_token", "jira ATATT3xFfGF0FAKEfakeFAKEfake0123=ABCDEF12 end", "FAKEfake"),
    ("auth_header", '{"accessToken": "FAKEfakeFAKEfake0123"}', "FAKEfake"),
    ("auth_header", '{"clientSecret":"FAKEfakeFAKEfake0123"}', "FAKEfake"),
    ("auth_header", "refreshToken=FAKEfakeFAKEfake0123", "FAKEfake"),
    ("auth_header", "privateKey: FAKEfakeFAKEfake0123", "FAKEfake"),
    ("auth_header", '{"token": "FAKEfakeFAKEfake0123"}', "FAKEfake"),
    ("auth_header", "secret: FAKEfakeFAKEfake0123", "FAKEfake"),
    ("cookie", "Cookie: theme=dark; session=FAKEfakeFAKEfake0123", "FAKEfake"),
    ("cookie", "Set-Cookie: sid=FAKEfakeFAKEfake0123; Path=/; HttpOnly", "FAKEfake"),
    ("docker_auth", '{"auths": {"registry.example": {"auth": "ZmFrZXVzZXI6RkFLRWZha2VGQUtF"}}}', "ZmFrZXVz"),
    ("azure_sas", "https://acct.blob.core.windows.net/c/b?sv=2022-11-02&sig=FAKEfakeFAKEfake0123%2Bab%3D", "FAKEfake"),
    ("url_credentials", "git clone https://FAKEfakeFAKEfakeFAKEfake0123@git.example/acme/api.git", "FAKEfake"),
)

SECRETS = (
    ("bearer_token", "Authorization: Bearer abcdef0123456789ABCDEF0123456789", "abcdef0123"),
    ("api_key", "key=sk-or-v1-deadbeefcafebabe1234567890abcdef", "deadbeef"),
    ("api_key", "use sk-ant-FAKEfakeFAKEfake0123 here", "FAKEfake"),
    ("stripe_key", "stripe=rk_live_FAKEfakeFAKE1234", "FAKEfakeFAKE"),
    ("stripe_key", "stripe=sk_live_FAKEfakeFAKE1234", "FAKEfakeFAKE"),
    ("github_token", "token=ghp_FAKEfakeFAKEfakeFAKEfake012345678", "FAKEfake"),
    ("github_token", "token=gho_FAKEfakeFAKEfakeFAKEfake012345678", "FAKEfake"),
    ("github_token", "token=ghu_FAKEfakeFAKEfakeFAKEfake012345678", "FAKEfake"),
    ("github_token", "token=ghs_FAKEfakeFAKEfakeFAKEfake012345678", "FAKEfake"),
    ("github_token", "token=ghr_FAKEfakeFAKEfakeFAKEfake012345678", "FAKEfake"),
    ("github_token", "pat github_pat_FAKEfake_FAKEfake_0123456789 end", "FAKEfake"),
    ("grafana_token", "grafana glsa_FAKEfakeFAKEfakeFAKEfake0123_abcd1234 end", "FAKEfake"),
    ("grafana_token", "cloud glc_FAKEfakeFAKEfakeFAKEfake0123456789 end", "FAKEfake"),
    ("aws_key", "AKIAFAKEFAKEFAKEFAKE", "FAKEFAKE"),
    ("aws_key", "(AKIAFAKEFAKEFAKEFAKE)", "FAKEFAKE"),
    ("aws_key", '"ASIAFAKEFAKEFAKEFAKE",', "FAKEFAKE"),
    ("aws_key", "aws_access_key_id ASIAFAKEFAKEFAKEFAKE", "ASIAFAKE"),
    ("google_api_key", "the key AIzaSyFAKEfake0123456789abcdefghijkl is leaked", "AIzaSy"),
    ("google_api_key", "export it: AQ.AbFAKEfake0123456789abcdefghijklmn-_FAKE done", "AQ.AbFAKE"),
    ("google_oauth", "refresh 1//0gFAKEfakeFAKEfake0123456789 end", "FAKEfake"),
    ("meta_token", "fb=EAAFAKEfakeFAKEfake0123456789", "FAKEfake"),
    ("telegram_token", "TG 123456789:AAFAKEfakeFAKEfakeFAKEfake0123456789 done", "FAKEfake"),
    ("telegram_token", "token 123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11 ok", "ABC-DEF1234"),
    ("ghl_token", "ghl=pit-DEADBEEF-FACE-4B0B-BEEF-CAFEBABE1234", "DEADBEEF"),
    ("slack_token", "slack=xoxb-1234567890-abcdefghij", "xoxb-1234"),
    ("slack_token", "app xapp-1-FAKEFAKEFAKE-0123456789 end", "FAKEFAKE"),
    ("jwt", "jwt=eyJFAKEfakeFAKEfake.eyJFAKEfakeFAKEfake.FAKEfakeFAKEfakeFAKEfake", "FAKEfake"),
    (
        "base64_json_token",
        "cloudflared service install eyJhIjoiRkFLRUZBS0VGQUtFRkFLRUZBS0VGQUtFIiwidCI6IkZBS0VGQUtFIn0=",
        "eyJhIjoi",
    ),
    (
        "private_key",
        "before\n-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n"
        "-----END OPENSSH PRIVATE KEY-----\nafter",
        "b3BlbnNz",
    ),
    ("url_credentials", "connect to postgres://admin:hunter2@db.internal/prod", "hunter2"),
    ("url_credentials", "clone https://x-access-token:FAKEfake0123@github.com/acme/api.git", "FAKEfake"),
    ("auth_header", "X-Amz-Security-Token: FAKEfakeFAKEfake0123456789", "FAKEfake"),
    ("auth_header", "Private-Token: FAKEfakeFAKEfake0123456789", "FAKEfake"),
    ("auth_header", "X-Api-Key: FAKEfakeFAKEfake0123456789", "FAKEfake"),
    ("auth_header", "Api-Key: FAKEfakeFAKEfake0123456789", "FAKEfake"),
    ("auth_header", "X-Auth-Token: FAKEfakeFAKEfake0123456789", "FAKEfake"),
    ("auth_header", "Ocp-Apim-Subscription-Key: FAKEfakeFAKEfake0123456789", "FAKEfake"),
    ("auth_header", "X-Goog-Api-Key: FAKEfakeFAKEfake0123456789", "FAKEfake"),
    ("auth_header", "X-RapidAPI-Key: FAKEfakeFAKEfake0123456789", "FAKEfake"),
    ("auth_header", "Acme-Authentication: FAKEfake0123456789abcdef0123456789abcdef", "FAKEfake"),
    ("auth_header", "x-api-key: FAKEfakeFAKEfake0123456789", "FAKEfake"),
    ("auth_header", "Authorization: Basic YWRtaW46c2VjcmV0cGFzc3dvcmQ=", "YWRtaW46"),
    ("auth_header", "authorization: Token FAKEfake0123456789", "FAKEfake"),
    ("auth_header", "Proxy-Authorization: Digest cmVhbG09ZXhhbXBsZQ==", "cmVhbG09"),
    ("auth_header", '{"db_password":"correct-horse-battery"}', "correct-horse"),
    ("auth_header", '{"password": "hunter2hunter2"}', "hunter2"),
    ("auth_header", '{"client-token":"FAKEfake0123456789"}', "FAKEfake"),
    ("auth_header", "DefaultEndpointsProtocol=https;AccountName=x;AccountKey=FAKEfake0123456789==;", "FAKEfake"),
    ("auth_header", "//registry.npmjs.org/:_authToken=npm_FAKEfake0123456789abcdefghij", "FAKEfake"),
    ("env_secret", "OPENAI_API_KEY=sk-leak-1234567890abcdef", "sk-leak"),
    ("env_secret", "export GH_TOKEN=fakefake", "fakefake"),
    ("env_secret", "AWS_SECRET_ACCESS_KEY: FAKEfakeFAKEfakeFAKEfake", "FAKEfake"),
    ("env_secret", "MY_INTERNAL_API_KEY=aaaaaaaaaaaa", "aaaaaaaaaaaa"),
    ("env_secret", "SOMETHING_SECRET=foo", "=foo"),
    ("env_secret", "DB_PASSWORD=hunter2", "hunter2"),
    ("env_secret", '"api_key": "FAKEfake0123456789abcdef"', "FAKEfake"),
    ("env_secret", "LITESTREAM_ACCESS_KEY_ID=fake0000fake0000fake0000fake0000", "fake0000"),
    ("env_secret", "AI_MEMORY_AUTH_TOKEN_PEPPER=fakepepperfakepepperfakepepper00", "fakepepper"),
    ("env_secret", "PASSWORD_SALT: fakesaltfakesalt00", "fakesalt"),
    ("env_secret", "GPG_PASSPHRASE=correct-horse-fake", "correct-horse"),
    ("env_secret", "RELEASE_SIGNING_KEY=fakesigningkey000", "fakesigningkey"),
    ("credential_path", "see /home/user/.ssh/id_ed25519", "/home/user"),
    ("credential_path", "read /home/user/.aws/credentials", "/home/user"),
    ("credential_path", "open /home/user/.kube/config", "/home/user"),
    ("credential_path", "ls /home/user/.gnupg/private-keys-v1.d", "/home/user"),
    ("credential_path", "cat /home/user/.config/gcloud/credentials.db", "/home/user"),
    ("credential_path", "read C:\\Users\\alice\\.ssh\\id_rsa", "alice"),
    ("credential_path", "copy C:\\Users\\alice\\.aws\\credentials", "alice"),
) + MORE_SECRETS

EXACT = (
    ("found ghp_FAKEfakeFAKEfakeFAKEfake012345678 here", "found [REDACTED:github_token] here"),
    ("X-Api-Key: Bearer FAKEfakeFAKEfake0123456789", "X-Api-Key: [REDACTED:bearer_token]"),
    (
        "cloudflared service install eyJhIjoiRkFLRUZBS0VGQUtFRkFLRUZBS0VGQUtFIiwidCI6IkZBS0VGQUtFIn0=",
        "cloudflared service install [REDACTED:base64_json_token]",
    ),
    ("connect to postgres://admin:hunter2@db.internal/prod now", "connect to [REDACTED:url_credentials] now"),
    ("set KUBECONFIG=/home/user/.kube/config", "set KUBECONFIG=[REDACTED:credential_path]"),
    ("see /home/user/.ssh/id_ed25519 first", "see [REDACTED:credential_path] first"),
    ("DB_PASSWORD=hunter2 and more", "[REDACTED:env_secret] and more"),
    ("TG 123456789:AAFAKEfakeFAKEfakeFAKEfake0123456789 done", "TG [REDACTED:telegram_token] done"),
)

UNTOUCHED = (
    "commit 1f0775428a9e4b1c2d3e4f5a6b7c8d9e0f1a2b3c",
    "sha256 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
    "request 3b58f2d3-c1ac-81b2-b387-dd04ff9a3d11",
    "version 2.4.2",
    "payload eyJhIjoi",
    "add a pinch of SALT and a KEY_ID column",
    "let api_key_id = row.get(0);",
    "pub password_salt: String,",
    "cache_key_id: abc123",
    "see AQ.Ab for details",
    "AQ.Xyz0123456789abcdefghijklmnopqrstuvwxyz",
    "ASIAPACIFICREGION",
    "rollout to ASIAEAST1CLUSTER tonight",
    "pit-stop-strategy-analysis for the race",
    "the AKIA meeting notes",
    "EAA is the airport code",
    "harmless b3BlbnNzaC1rZXktdjEAAAAA value",
    "timestamp 1234567:30 remaining",
    "map 127.0.0.1:8080 to the proxy",
    "built 2026:08 release notes",
    "aspect ratio 16:9 widescreen",
    "ports 8080:my-service-name-here",
    "00:00:00,000 --> 00:00:04,120 caption",
    "commit 12345678:deadbeefcafebabe0123456789abcdef",
    "Idempotency-Key: 00000000-0000-0000-0000-000000000000",
    "Continuation-Token: 0000000000000000000000",
    "Next-Page-Token: 0000000000000000000000000000",
    "Partition-Key: user-000000000000001",
    "Cache-Key: v2-catalog-000000000000",
    "Content-Type: application/json;charset=utf-8",
    "Accept-Language: en-US,en;q=0.9",
    "User-Agent: ExampleApp/3.1 ExampleOS/27.0 build/24A431",
    "Cache-Control: max-age=0, s-maxage=0, no-cache, no-store",
    "X-Request-Context: 000000-1,29 t:example99",
    "Content-Length: 4911",
    "Access-Control-Allow-Credentials: true",
    "Idempotency-Key: abc",
    "note: the password is stored in 1Password",
    "fetch https://example.com:8443/path and http://localhost:3000/health",
    "open /usr/lib/python3/site-packages/foo/bar.py and src/login.py",
    "session_id: 3b58f2d3-c1ac-81b2-b387-dd04ff9a3d11",
    "started: 2026-12-10T14:03:22Z",
    "fix the login timeout in aiml/session_page.py",
)


class BuiltinPatternTests(unittest.TestCase):
    def setUp(self) -> None:
        self.redactor = Redactor()

    def test_each_secret_is_replaced_with_its_pattern_name(self) -> None:
        for name, text, leaked in SECRETS:
            with self.subTest(text=text):
                out = self.redactor.scrub(text)
                self.assertIn("[REDACTED:" + name + "]", out)
                self.assertNotIn(leaked, out)

    def test_every_builtin_name_has_a_positive_case(self) -> None:
        self.assertEqual({name for name, _ in BUILTIN_PATTERNS}, {name for name, _, _ in SECRETS})

    def test_exact_replacements_keep_the_surrounding_text(self) -> None:
        for text, expected in EXACT:
            with self.subTest(text=text):
                self.assertEqual(self.redactor.scrub(text), expected)

    def test_ordinary_text_is_untouched(self) -> None:
        for text in UNTOUCHED:
            with self.subTest(text=text):
                self.assertEqual(self.redactor.scrub(text), text)

    def test_scrub_is_idempotent(self) -> None:
        for _, text, _ in SECRETS:
            with self.subTest(text=text):
                once = self.redactor.scrub(text)
                self.assertEqual(self.redactor.scrub(once), once)

    def test_more_token_forms_are_redacted(self) -> None:
        for name, text, leaked in MORE_SECRETS:
            with self.subTest(text=text):
                out = self.redactor.scrub(text)
                self.assertIn("[REDACTED:" + name + "]", out)
                self.assertNotIn(leaked, out)

    def test_keyed_forms_keep_their_key(self) -> None:
        cases = (
            ("Cookie: theme=dark; session=FAKEfakeFAKEfake0123", "Cookie: [REDACTED:cookie]"),
            ('{"auth": "ZmFrZXVzZXI6RkFLRWZha2VGQUtF"}', '{"auth": "[REDACTED:docker_auth]"}'),
            ("https://a.example/b?sig=FAKEfakeFAKEfake0123&se=2", "https://a.example/b?sig=[REDACTED:azure_sas]&se=2"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(self.redactor.scrub(text), expected)

    def test_near_misses_of_the_new_forms_are_untouched(self) -> None:
        for text in (
            "Cookie: a=b",
            "the cookie: policy page",
            "token: abc",
            "Next-Page-Token: 0000000000000000000000",
            "the auth header",
            '{"auth": "short"}',
            "shelf_FAKEfakeFAKEfakeFAKEfake0123456789",
            "a?sig=short",
            "mail https://user@example.com/x",
            "glpat-short and hf_short and npm_short",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.redactor.scrub(text), text)

    def test_windows_credential_paths_do_not_leak_the_profile(self) -> None:
        for text in (
            "KUBECONFIG=C:\\Users\\alice\\.kube\\config",
            "GNUPGHOME=C:\\Users\\alice\\.gnupg\\private-keys-v1.d",
            "gcloud auth C:\\Users\\alice\\.config\\gcloud\\credentials.db",
        ):
            with self.subTest(text=text):
                out = self.redactor.scrub(text)
                self.assertIn("[REDACTED:credential_path]", out)
                self.assertNotIn("alice", out)

    def test_private_key_block_keeps_text_around_it(self) -> None:
        out = self.redactor.scrub(
            "before\n-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\nRkFLRUZBS0U=\n"
            "-----END RSA PRIVATE KEY-----\nafter"
        )
        self.assertEqual(out, "before\n[REDACTED:private_key]\nafter")

    def test_pgp_private_key_block_is_redacted(self) -> None:
        out = self.redactor.scrub(
            "before\n-----BEGIN PGP PRIVATE KEY BLOCK-----\n\nlQOYBFAKEfakeFAKE\n=FAKE\n"
            "-----END PGP PRIVATE KEY BLOCK-----\nafter"
        )
        self.assertEqual(out, "before\n[REDACTED:private_key]\nafter")

    def test_private_key_without_end_line_redacts_only_the_key_block(self) -> None:
        cases = (
            (
                "head -3 id_rsa\n-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\nRkFLRUZBS0U=",
                "head -3 id_rsa\n[REDACTED:private_key]",
            ),
            (
                "head -3 id_rsa\n-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n-----\nRkFLRUZBS0U=",
                "head -3 id_rsa\n[REDACTED:private_key]\n-----\nRkFLRUZBS0U=",
            ),
            (
                "-----BEGIN OPENSSH PRIVATE KEY-----\r\nb3BlbnNz \r\nRkFLRUZB\r\n\r\nAfter the key, ordinary notes.",
                "[REDACTED:private_key]\n\r\nAfter the key, ordinary notes.",
            ),
            (
                "-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,FAKEFAKE\n\n"
                "RkFLRUZBS0U=\nRkFLRUZBS0U=\n\nnext paragraph",
                "[REDACTED:private_key]\n\nnext paragraph",
            ),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(self.redactor.scrub(text), expected)

    def test_a_mention_of_a_key_header_is_not_a_key_block(self) -> None:
        for text in (
            "the docs say files start with -----BEGIN PRIVATE KEY----- and end with a footer",
            'src/pem.py:4:    if line.startswith("-----BEGIN RSA PRIVATE KEY-----"):\n'
            "src/pem.py:5:        return parse_rsa(lines)\nsrc/pem.py:9:    raise ValueError(line)",
            "-----BEGIN RSA PRIVATE KEY-----\nThis is how a PEM file starts.\nThe rest stays.",
            "-----BEGIN PRIVATE KEY-----\n\nMIIEFAKEfake",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.redactor.scrub(text), text)

    def test_a_long_document_survives_a_key_header_mention(self) -> None:
        text = "# PEM notes\nKeys open with -----BEGIN RSA PRIVATE KEY----- on a line.\n" + "".join(
            "line " + str(number) + " of ordinary notes, nothing secret here.\n" for number in range(2000)
        )
        self.assertEqual(self.redactor.scrub(text), text)

    def test_url_path_base64_token_is_redacted(self) -> None:
        out = self.redactor.scrub(
            "https://x.example/cb/eyJhIjoiRkFLRUZBS0VGQUtFRkFLRUZBS0VGQUtFIiwidCI6IkZBS0VGQUtFIn0="
        )
        self.assertEqual(out, "https://x.example/cb/[REDACTED:base64_json_token]")

    def test_single_quoted_env_names_are_redacted(self) -> None:
        cases = (
            ("{'api_key': 'FAKEfakeFAKEfake0123'}", "{'[REDACTED:env_secret]'}"),
            ("{'GH_TOKEN': 'FAKE fake'}", "{'[REDACTED:env_secret]'}"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(self.redactor.scrub(text), expected)

    def test_a_quoted_value_keeps_its_closing_quote(self) -> None:
        out = self.redactor.scrub('{"cmd": "login", "password": "two words here fake", "ok": true}')
        self.assertEqual(out, '{"cmd": "login", "[REDACTED:auth_header]", "ok": true}')
        self.assertEqual(out.count('"') % 2, 0)

    def test_single_quoted_values_are_redacted(self) -> None:
        cases = (
            ("password: 'hunter2hunter2'", "[REDACTED:auth_header]'"),
            ("password = 'hunter2hunter2'", "[REDACTED:auth_header]'"),
            ("PGPASSWORD='hunter2hunter2' psql", "[REDACTED:auth_header]' psql"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(self.redactor.scrub(text), expected)

    def test_quoted_values_with_spaces_are_redacted_whole(self) -> None:
        cases = (
            ('DB_PASSWORD="correct horse battery"', '[REDACTED:auth_header]"'),
            ('{"password": "two words here fake"}', '{"[REDACTED:auth_header]"}'),
            ('GH_TOKEN="fake fake"', '[REDACTED:env_secret]"'),
            ("export API_TOKEN='two fake words' now", "export [REDACTED:env_secret]' now"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(self.redactor.scrub(text), expected)

    def test_url_with_an_empty_user_is_redacted(self) -> None:
        out = self.redactor.scrub("connect redis://:FAKEfake0123@cache.internal:6379/0 now")
        self.assertEqual(out, "connect [REDACTED:url_credentials] now")

    def test_short_quoted_values_and_plain_urls_are_untouched(self) -> None:
        for text in (
            "password: 'x'",
            'password = "short"',
            "print('password: ' + label)",
            "she typed 'hello world' into the password field",
            "see https://example.com:8443/docs and redis://cache.internal:6379/0",
            "BEGIN PRIVATE KEY is a header, not a block",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.redactor.scrub(text), text)


class ControlCharacterTests(unittest.TestCase):
    def test_strips_escape_sequences_controls_bidi_and_lone_surrogates(self) -> None:
        out = Redactor().scrub(
            "red \x1b[31mtext\x1b[0m title \x1b]0;pwned\x07bidi \u202ereversed\u202c nul \x00"
            "surrogate \ud83d end\n\ttabbed"
        )
        self.assertEqual(out, "red text title bidi reversed nul surrogate  end\n\ttabbed")
        out.encode("utf-8")

    def test_an_escape_inside_a_secret_does_not_hide_it(self) -> None:
        out = Redactor().scrub("token=ghp_FAKEfakeFAKE\x1b[0mfakeFAKEfake012345678")
        self.assertEqual(out, "token=[REDACTED:github_token]")

    def test_split_escape_sequences_do_not_hide_a_secret(self) -> None:
        for split in ("\x1b(B", "\x1b\x1b[0m[0m", "\x1b\x00[0m"):
            with self.subTest(split=split):
                out = Redactor().scrub("token=ghp_FAKEfa" + split + "keFAKEfakeFAKEfake012345678")
                self.assertEqual(out, "token=[REDACTED:github_token]")

    def test_a_bell_inside_a_secret_does_not_hide_it(self) -> None:
        out = Redactor().scrub("token=ghp_FAKEfa\x1b\x07[0mkeFAKEfakeFAKEfake012345678")
        self.assertEqual(out, "token=[REDACTED:github_token]")

    def test_invisible_characters_do_not_hide_a_secret(self) -> None:
        for split in ("\u200b", "\u00ad"):
            with self.subTest(split=split):
                out = Redactor().scrub("token=ghp_FAKEfa" + split + "keFAKEfakeFAKEfake012345678")
                self.assertEqual(out, "token=[REDACTED:github_token]")


class InvisibleCharacterTests(unittest.TestCase):
    INVISIBLE = ("\u061c", "\u200c", "\u200d", "\u200e", "\u200f", "\u2060", "\u2061", "\u2062", "\u2063",
                 "\u2064", "\ufeff")

    def test_every_invisible_character_is_stripped_and_cannot_hide_a_secret(self) -> None:
        for split in self.INVISIBLE:
            with self.subTest(code_point=hex(ord(split))):
                out = Redactor().scrub("token=ghp_FAKEfa" + split + "keFAKEfakeFAKEfake012345678")
                self.assertEqual(out, "token=[REDACTED:github_token]")

    def test_left_to_right_right_to_left_and_arabic_marks_are_stripped(self) -> None:
        out = Redactor().scrub("a\u200eb\u200fc\u061cd \ufeffe")
        self.assertEqual(out, "abcd e")


class BearerJoinerTests(unittest.TestCase):
    JOINERS = ("\u200b", "\ufe0f", "\x85", "\x00", "\x01", "\x1f", "\x1b", "\x1b[0m", "\u2060", "\U000e0020",
               "\u3164", "\ue000", "\u200b \u200b", "\u200b\u200b")

    def test_bearer_joined_to_its_token_by_a_hidden_character_is_redacted(self) -> None:
        for joiner in self.JOINERS:
            with self.subTest(code_points=[hex(ord(char)) for char in joiner]):
                out = Redactor().scrub("auth Bearer" + joiner + "abcdefghijklmnop1234 end")
                self.assertEqual(out, "auth [REDACTED:bearer_token] end")

    def test_a_joined_bearer_token_also_split_inside_is_redacted(self) -> None:
        for text in ("Bearer\u200babcdefgh\u200bijklmnop1234", "Bearer\x1b[0mabcdefgh\u2060ijklmnop1234",
                     "Bearer\ufe0fa\u200bbcdefghijklmnop1234"):
            with self.subTest(text=text):
                self.assertEqual(Redactor().scrub("auth " + text + " end"), "auth [REDACTED:bearer_token] end")

    def test_find_reports_a_joined_bearer_token(self) -> None:
        findings = Redactor().find("Bearer\u200babcdefghijklmnop1234")
        self.assertEqual([finding.pattern for finding in findings], ["bearer_token"])

    def test_prose_and_identifiers_with_bearer_are_untouched(self) -> None:
        for text in ("the bearer of bad news", "BearerTokenAuthenticationHandler", "use a bearer token here",
                     "bearer\u200b, then abcdefghijklmnop1234", "a bearer\nof news", "bearer\tof"):
            with self.subTest(text=text):
                self.assertEqual(Redactor().scrub(text), text.replace("\u200b", ""))
        self.assertEqual(Redactor().scrub("Bearer\u200bof bad news"), "Bearer of bad news")


class ConfiguredRedactorTests(unittest.TestCase):
    def test_extra_pattern_uses_its_configured_name(self) -> None:
        redactor = Redactor(extra_patterns=[RedactPattern(name="canary", regex=r"CANARY-[0-9]+")])
        self.assertEqual(redactor.scrub("found CANARY-42 here"), "found [REDACTED:canary] here")

    def test_allowlisted_match_survives(self) -> None:
        redactor = Redactor(allowlist=["PROJECT_TOKEN_PUBLIC"])
        text = "we use PROJECT_TOKEN_PUBLIC=abc internally"
        self.assertEqual(redactor.scrub(text), text)

    def test_allowlist_does_not_exempt_other_matches(self) -> None:
        redactor = Redactor(allowlist=["PROJECT_TOKEN_PUBLIC"])
        self.assertEqual(redactor.scrub("DB_PASSWORD=hunter2"), "[REDACTED:env_secret]")


class AllowlistSpanTests(unittest.TestCase):
    def test_an_allowlisted_secret_is_kept_by_scrub_and_find(self) -> None:
        redactor = Redactor(allowlist=[TOKEN])
        text = "public test token " + TOKEN + " here"
        self.assertEqual(redactor.scrub(text), text)
        self.assertEqual(redactor.find(text), [])

    def test_an_entry_matching_only_the_kept_text_does_not_exempt_the_secret(self) -> None:
        redactor = Redactor(allowlist=["KUBECONFIG="])
        text = "set KUBECONFIG=/home/user/.kube/config"
        self.assertEqual(redactor.scrub(text), "set KUBECONFIG=[REDACTED:credential_path]")
        self.assertEqual([f.pattern for f in redactor.find(text)], ["credential_path"])

    def test_a_short_entry_does_not_exempt_a_token_found_by_its_own_pattern(self) -> None:
        redactor = Redactor(allowlist=["TOKEN"])
        text = "GITHUB_TOKEN=" + TOKEN
        self.assertNotIn("FAKEfake", redactor.scrub(text))
        self.assertEqual([f.pattern for f in redactor.find(text)], ["github_token"])


class ScrubSpeedTests(unittest.TestCase):
    def test_long_unbroken_inputs_are_scrubbed_in_linear_time(self) -> None:
        cases = (
            "X" + "-a" * 4000 + "-harmless: " + "F" * 40,
            "a" * 100000,
            "3f9a2b7c" * 12500,
            "/a" * 8000,
            "a://b:" * 5000,
            '{"url":"https://example.com:8443/path/to/thing","name":"value-here"},' * 1500,
        )
        redactor = Redactor()
        for text in cases:
            with self.subTest(prefix=text[:24]):
                started = time.monotonic()
                self.assertEqual(redactor.scrub(text), text)
                self.assertLess(time.monotonic() - started, 2.0)

    def test_repeated_prefixes_are_scrubbed_in_linear_time(self) -> None:
        cases = (
            ("eyJ" * 40000, "[REDACTED:base64_json_token]"),
            ("+eyJ" * 40000, "+[REDACTED:base64_json_token]"),
            ("/eyJ" * 40000, "/[REDACTED:base64_json_token]"),
            ("AWS_ACCESS_KEY" * 8000, "AWS_ACCESS_KEY" * 8000),
            ("-----BEGIN PRIVATE KEY-----" * 2000, "-----BEGIN PRIVATE KEY-----" * 2000),
            ("-----BEGIN PRIVATE KEY-----\n" * 20000, "-----BEGIN PRIVATE KEY-----\n" * 20000),
            ("-----BEGIN PRIVATE KEY-----\nRkFLRUZB\n" * 20000, "[REDACTED:private_key]\n" * 20000),
        )
        redactor = Redactor()
        for text, expected in cases:
            with self.subTest(prefix=text[:24]):
                started = time.monotonic()
                self.assertEqual(redactor.scrub(text), expected)
                self.assertLess(time.monotonic() - started, 2.0)

    def test_new_patterns_stay_linear_on_their_repeated_prefixes(self) -> None:
        redactor = Redactor()
        prefixes = ("glpat-", "hf_", "npm_", "pypi-AgEI", "ATATT", "accessToken", "client-secret", "token:", "secret=",
                    "Cookie:", "Set-Cookie: a", '"auth":', '"auth": "', "?sig=", "&sig=", "https://", "a://", "a://b@")
        for prefix in prefixes:
            text = prefix * (120000 // len(prefix))
            with self.subTest(prefix=prefix):
                started = time.monotonic()
                scrubbed = redactor.scrub(text)
                self.assertEqual(redactor.find(scrubbed), [])
                self.assertLess(time.monotonic() - started, 2.0)

    def test_prefixed_aws_variable_is_redacted_whole(self) -> None:
        self.assertEqual(Redactor().scrub("MY_AWS_ACCESS_KEY=FAKEfake0123"), "[REDACTED:env_secret]")

    def test_adversarial_header_name_is_still_redacted(self) -> None:
        secret = "F" * 40
        out = Redactor().scrub("X" + "-a" * 4000 + "-auth-token: " + secret)
        self.assertEqual(out, "[REDACTED:auth_header]")


class FindTests(unittest.TestCase):
    def setUp(self) -> None:
        self.redactor = Redactor()

    def test_reports_pattern_name_and_span(self) -> None:
        text = "x ghp_FAKEfakeFAKEfakeFAKEfake012345678 y"
        self.assertEqual(self.redactor.find(text), [Finding(pattern="github_token", start=2, end=39)])

    def test_span_excludes_text_the_scrubber_keeps(self) -> None:
        text = "set KUBECONFIG=/home/user/.kube/config"
        findings = self.redactor.find(text)
        self.assertEqual([(f.pattern, text[f.start : f.end]) for f in findings],
                         [("credential_path", "/home/user/.kube/config")])

    def test_clean_text_has_no_findings(self) -> None:
        for text in UNTOUCHED:
            with self.subTest(text=text):
                self.assertEqual(self.redactor.find(text), [])

    def test_scrubbed_text_has_no_findings(self) -> None:
        for _, text, _ in SECRETS:
            with self.subTest(text=text):
                self.assertEqual(self.redactor.find(self.redactor.scrub(text)), [])

    def test_a_secret_next_to_a_marker_is_still_found(self) -> None:
        text = "postgres://admin:hunter2@db.internal/[REDACTED:api_key] and DB_PASSWORD=[REDACTED:api_key]"
        self.assertEqual([f.pattern for f in self.redactor.find(text)], ["url_credentials"])

    def test_allowlisted_match_is_not_a_finding(self) -> None:
        redactor = Redactor(allowlist=["PROJECT_TOKEN_PUBLIC"])
        self.assertEqual(redactor.find("we use PROJECT_TOKEN_PUBLIC=abc internally"), [])
        self.assertEqual([f.pattern for f in redactor.find("DB_PASSWORD=hunter2")], ["env_secret"])

    def test_more_token_forms_are_found(self) -> None:
        for name, text, _ in MORE_SECRETS:
            with self.subTest(text=text):
                self.assertIn(name, [f.pattern for f in self.redactor.find(text)])

    def test_findings_are_sorted_by_position(self) -> None:
        text = "DB_PASSWORD=hunter2 then ghp_FAKEfakeFAKEfakeFAKEfake012345678"
        self.assertEqual([f.pattern for f in self.redactor.find(text)], ["env_secret", "github_token"])


class FindSeesWhatScrubSeesTests(unittest.TestCase):
    SPLITS = ("\x1b[0m", "\x1b(B", "\x00", "\x07", "\x1b]0;x\x07", "\x9b", "\u202e", "\u200b", "\u00ad", "\u200d",
              "\ufeff")

    def test_a_secret_split_by_an_invisible_sequence_is_found(self) -> None:
        redactor = Redactor()
        for name, text, leaked in SECRETS:
            middle = len(leaked) // 2
            for split in self.SPLITS:
                hidden = text.replace(leaked, leaked[:middle] + split + leaked[middle:], 1)
                with self.subTest(text=text, split=split):
                    self.assertNotEqual(hidden, text)
                    self.assertIn(name, [f.pattern for f in redactor.find(hidden)])
                    self.assertNotEqual(redactor.scrub(hidden), hidden)
                    self.assertEqual(redactor.find(redactor.scrub(hidden)), [])

    def test_spans_refer_to_the_stripped_text(self) -> None:
        text = "\x1b[1mx\x1b[0m " + TOKEN
        self.assertEqual(Redactor().find(text), [Finding(pattern="github_token", start=2, end=2 + len(TOKEN))])


class TruncateTests(unittest.TestCase):
    def test_marker_text(self) -> None:
        self.assertEqual(TRUNCATION_MARKER, "…[truncated]")
        self.assertEqual(len(TRUNCATION_MARKER.encode("utf-8")), 14)

    def test_short_text_is_unchanged(self) -> None:
        self.assertEqual(truncate_utf8("unchanged", 9), "unchanged")
        self.assertEqual(truncate_utf8("ééé", 6), "ééé")
        self.assertEqual(truncate_utf8("", 0), "")

    def test_cut_text_ends_with_the_marker_and_fits_the_cap(self) -> None:
        self.assertEqual(truncate_utf8("a" * 100, 20), "aaaaaa…[truncated]")
        self.assertEqual(len(truncate_utf8("a" * 100, 20).encode("utf-8")), 20)

    def test_never_splits_a_multibyte_character(self) -> None:
        self.assertEqual(truncate_utf8("é" * 50, 21), "ééé…[truncated]")
        self.assertEqual(truncate_utf8("日本語" * 20, 20), "日本…[truncated]")
        self.assertEqual(truncate_utf8("😀" * 20, 21), "😀…[truncated]")

    def test_cap_smaller_than_the_marker_gives_an_empty_string(self) -> None:
        self.assertEqual(truncate_utf8("a" * 100, 13), "")
        self.assertEqual(truncate_utf8("a" * 100, 14), "…[truncated]")


class RedactAndCapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.redactor = Redactor()

    def test_window_constants(self) -> None:
        self.assertEqual((SCRUB_WINDOW_FACTOR, SCRUB_GUARD_CHARS), (4, 8192))

    def test_short_text_is_only_scrubbed(self) -> None:
        self.assertEqual(redact_and_cap(self.redactor, "token " + TOKEN, 2000), "token [REDACTED:github_token]")

    def test_a_secret_straddling_the_cap_is_scrubbed_before_the_cut(self) -> None:
        text = "x" * 1980 + " " + TOKEN + " tail"
        out = redact_and_cap(self.redactor, text, 2000)
        self.assertNotIn("ghp_", out)
        self.assertLessEqual(len(out.encode("utf-8")), 2000)
        self.assertTrue(out.endswith(TRUNCATION_MARKER))

    def test_long_text_is_cut_to_the_cap(self) -> None:
        out = redact_and_cap(self.redactor, "é" * 100000, 2000)
        self.assertLessEqual(len(out.encode("utf-8")), 2000)
        self.assertEqual(out, "é" * 993 + TRUNCATION_MARKER)

    def test_only_a_bounded_window_of_a_huge_input_is_scrubbed(self) -> None:
        seen = []

        class Recording(Redactor):
            def scrub(self, text: str) -> str:
                seen.append(len(text))
                return super().scrub(text)

        out = redact_and_cap(Recording(), "word " * 2000000, 2000)
        self.assertEqual(seen, [2000 * 4 + 8192])
        self.assertTrue(out.endswith(TRUNCATION_MARKER))
        self.assertLessEqual(len(out.encode("utf-8")), 2000)

    def test_a_secret_straddling_the_window_edge_never_reaches_the_output(self) -> None:
        window = 2000 * 4 + 8192
        fillers = {
            "plain": "x" * (window - 20),
            "shrinking": (("DB_PASSWORD=" + "p" * 400 + " ") * 40)[: window - 20],
        }
        for name, filler in fillers.items():
            with self.subTest(filler=name):
                self.assertEqual(len(filler), window - 20)
                out = redact_and_cap(self.redactor, filler + " " + TOKEN + " tail", 2000)
                self.assertNotIn("ghp_", out)
                self.assertNotIn("FAKEfake", out)
                self.assertTrue(out.endswith(TRUNCATION_MARKER))
                self.assertLessEqual(len(out.encode("utf-8")), 2000)


if __name__ == "__main__":
    unittest.main()
