import unittest

from proxy_auth_forwarder import parse_upstream_proxy


class ProxyAuthForwarderTests(unittest.TestCase):
    def test_parse_upstream_proxy_with_credentials(self):
        proxy = parse_upstream_proxy("http://user-session-1:pass123@gateway.example.com:10000")

        self.assertIsNotNone(proxy)
        self.assertEqual(proxy.scheme, "http")
        self.assertEqual(proxy.host, "gateway.example.com")
        self.assertEqual(proxy.port, 10000)
        self.assertEqual(proxy.username, "user-session-1")
        self.assertEqual(proxy.password, "pass123")

    def test_parse_upstream_proxy_returns_none_without_credentials(self):
        self.assertIsNone(parse_upstream_proxy("http://gateway.example.com:10000"))
        self.assertIsNone(parse_upstream_proxy("socks5://user:pass@gateway.example.com:10000"))


if __name__ == "__main__":
    unittest.main()
