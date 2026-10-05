import sys
from pathlib import Path


TOOLS = Path(__file__).resolve().parents[3] / "tools"
sys.path.insert(0, str(TOOLS))

import builtwith_public_discover as bw  # noqa: E402


def test_public_table_parser_keeps_domains_and_reported_count():
    source = """
      <h1>Websites using SuccessFactors</h1>
      <h2>Download a list of all 2,940 current SuccessFactors customers</h2>
      <table><tr><td>jobs.example.com</td><td>$10</td></tr>
      <tr><td>WWW.CAREERS.TEST.CO.UK</td><td>100</td></tr></table>
    """
    assert bw.parse_public_page(source) == (
        ["careers.test.co.uk", "jobs.example.com"], 2940)
