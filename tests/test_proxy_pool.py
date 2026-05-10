import os
import tempfile
import unittest

from proxy_pool import ProxyPool, choose_working_proxy, load_proxy_pool_from_config, normalize_proxy_url


class ProxyPoolTests(unittest.TestCase):
    def test_normalize_proxy_url_adds_http_scheme(self):
        proxy = normalize_proxy_url("user:pass@gateway.example.com:10000")

        self.assertEqual(proxy, "http://user:pass@gateway.example.com:10000")

    def test_load_proxy_pool_from_file_and_fallback_config(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            proxy_file = os.path.join(tmpdir, "proxies.txt")
            with open(proxy_file, "w", encoding="utf-8") as f:
                f.write("file-user:pass@gateway.example.com:10000\n")

            pool = load_proxy_pool_from_config(
                {
                    "browser_proxy": "fallback:pass@gateway.example.com:10000",
                    "browser_proxy_file": "proxies.txt",
                },
                tmpdir,
            )

        self.assertEqual(pool.proxies, ["http://file-user:pass@gateway.example.com:10000"])

    def test_choose_working_proxy_removes_failed_proxy_from_pool_and_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            proxy_file = os.path.join(tmpdir, "proxies.txt")
            bad_proxy = "http://bad:pass@gateway.example.com:10000"
            good_proxy = "http://good:pass@gateway.example.com:10000"
            with open(proxy_file, "w", encoding="utf-8") as f:
                f.write(bad_proxy + "\n")
                f.write(good_proxy + "\n")

            pool = ProxyPool(
                [bad_proxy, good_proxy],
                source_file=proxy_file,
                mode="sequential",
                remove_bad=True,
            )

            chosen = choose_working_proxy(
                pool,
                checker=lambda proxy: proxy == good_proxy,
                max_attempts=2,
            )

            with open(proxy_file, "r", encoding="utf-8") as f:
                remaining = [line.strip() for line in f if line.strip()]

        self.assertEqual(chosen, good_proxy)
        self.assertEqual(pool.proxies, [good_proxy])
        self.assertEqual(remaining, [good_proxy])


if __name__ == "__main__":
    unittest.main()
