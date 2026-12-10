"""Stocktake bounds, spare holds, late supplements and concurrent query tests."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest

from service.application import Application
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError
from service.http_api import ApiServer
from service.scenario import load_steps, play
from tests import FIXTURE_DIRECTORY

AT = 1796760000


def row(zone, serial, complete, at=AT):
    return {"zone": zone, "serial": serial, "complete": complete, "recorded_at": at}


def venue_sheet():
    # 两区各20条：10 完整 + 10 残缺，其中 5 个残缺机号两区重合
    records = []
    for zone, prefix, uniq in (("north", "N", "N"), ("south", "S", "S")):
        records += [row(zone, f"{prefix}{1000+i}", True) for i in range(10)]
        records += [row(zone, f"A{i}?", False) for i in range(1, 6)]
        records += [row(zone, f"{uniq}{i}?", False) for i in range(6, 11)]
    return records


def supplement_sheet():
    mapping = {"north": {"A1?": "A9001", "A2?": "A9002", "A3?": "A9003", "A4?": "A9005", "A5?": "A9007",
                         "N6?": "N9006", "N7?": "N9007", "N8?": "N9008", "N9?": "N9009", "N10?": "N9010"},
               "south": {"A1?": "A9001", "A2?": "A9002", "A3?": "A9004", "A4?": "A9006", "A5?": "A9008",
                         "S6?": "S9006", "S7?": "S9007", "S8?": "S9008", "S9?": "S9009", "S10?": "S9010"}}
    return [row(zone, new, True, AT + 30) | {"supersedes": old}
            for zone, pairs in mapping.items() for old, new in pairs.items()]


class Workbench(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / "stocktake.sqlite3", configure, ACTIONS, REPLAY_ACTIONS)

    def call(self, action, data=None, request_id=None):
        return self.app.dispatch(action, data or {}, request_id)[0]

    def load_venue(self):
        return self.call("record-missing-machines", {"records": venue_sheet()})

    def register_spares(self, count, start=1):
        serials = [f"SP-{i:02d}" for i in range(start, start + count)]
        return self.call("register-spare-machines", {"registered_at": AT + 10, "serials": serials})


class RecordTests(Workbench):
    def test_one_machine_one_record_per_zone(self):
        first = self.call("record-missing-machines", {"records": [row("north", "N1000", True)]})
        self.assertEqual(first["recorded"], 1)
        replay = self.call("record-missing-machines", {"records": [row("north", "N1000", True)]})
        self.assertEqual((replay["recorded"], replay["replayed"]), (0, 1))
        # 同一机号在另一区是另一单
        other = self.call("record-missing-machines", {"records": [row("south", "N1000", True)]})
        self.assertEqual(other["recorded"], 1)
        page = self.call("query-missing-machines", {"limit": 100})
        self.assertEqual(page["total_records"], 2)

    def test_overlapping_incomplete_serials_bound_the_venue_loss(self):
        self.call("record-missing-machines", {"records": [row("north", "A1?", False), row("south", "A1?", False)]})
        result = self.call("query-missing-machines")
        # 两区残缺机号可能重合：至少 1 台（同一台），至多 2 台（各一台）
        self.assertEqual((result["min_missing"], result["max_missing"]), (1, 2))
        self.assertIsNone(result["actual_missing"])

    def test_complete_serials_merge_across_zones(self):
        self.call("record-missing-machines", {"records": [row("north", "M1001", True), row("south", "M1001", True)]})
        result = self.call("query-missing-machines")
        self.assertEqual((result["min_missing"], result["max_missing"], result["actual_missing"]), (1, 1, 1))

    def test_complete_serial_cannot_carry_a_wildcard(self):
        with self.assertRaises(ServiceError) as failed:
            self.call("record-missing-machines", {"records": [row("north", "A1?", True)]})
        self.assertEqual(failed.exception.code, "empty_batch")

    def test_bad_rows_are_quarantined_with_line_numbers(self):
        result = self.call("record-missing-machines", {"records": [row("north", "N1000", True), {"zone": "north"}]})
        self.assertEqual(result["recorded"], 1)
        self.assertEqual([line["line"] for line in result["quarantined"]], [2])

    def test_batch_rejects_repeated_machine_numbers(self):
        with self.assertRaises(ServiceError) as failed:
            self.call("record-missing-machines", {"records": [row("north", "N1000", True), row("north", "N1000", True)]})
        self.assertEqual(failed.exception.code, "duplicate_record")

    def test_incomplete_record_cannot_replace_a_complete_one(self):
        self.call("record-missing-machines", {"records": [row("north", "N1000", True)]})
        with self.assertRaises(ServiceError) as failed:
            self.call("record-missing-machines", {"records": [row("north", "N1000", False)]})
        self.assertEqual(failed.exception.code, "record_conflict")


class QueryTests(Workbench):
    def test_zone_filter_keeps_venue_wide_bounds(self):
        self.load_venue()
        # 只看一区，全场两数照旧，不少一台
        result = self.call("query-missing-machines", {"zone": "north", "limit": 100})
        self.assertEqual((result["min_missing"], result["max_missing"]), (35, 40))
        self.assertEqual((result["filtered_records"], result["total_records"]), (20, 40))
        self.assertEqual({entry["zone"] for entry in result["records"]}, {"north"})
        self.assertEqual([zone["zone"] for zone in result["zones"]], ["north", "south"])

    def test_pagination_keeps_bounds_and_covers_every_record(self):
        self.load_venue()
        seen = []
        for offset in range(0, 40, 7):
            page = self.call("query-missing-machines", {"limit": 7, "offset": offset})
            # 换页两数照旧
            self.assertEqual((page["min_missing"], page["max_missing"]), (35, 40))
            self.assertEqual(page["offset"], offset)
            seen += [(entry["zone"], entry["serial"]) for entry in page["records"]]
        self.assertEqual(len(seen), 40)
        self.assertEqual(len(set(seen)), 40)
        self.assertEqual(seen, sorted(seen))


class SpareTests(Workbench):
    def test_reserve_by_upper_bound_covers_the_venue(self):
        self.load_venue()
        self.register_spares(45)
        held = self.call("reserve-spare-machines", {"count": 40})
        self.assertTrue(held["guarantees_coverage"])
        coverage = self.call("query-spare-coverage")
        # 按上限留备用机能补齐
        self.assertEqual((coverage["needed"], coverage["shortfall"], coverage["covered"]), (40, 0, True))

    def test_reserving_less_lets_the_neighbor_borrow(self):
        self.load_venue()
        self.register_spares(45)
        self.call("reserve-spare-machines", {"count": 40})
        reduced = self.call("reserve-spare-machines", {"count": 36})
        self.assertEqual(len(reduced["released"]), 4)
        # 少留能让邻场开借
        loan = self.call("checkout-spare-machines",
                         {"receipt": "loan-1", "borrower": "east-yard", "lent_at": AT + 20, "count": 9})
        self.assertEqual(loan["count"], 9)
        coverage = self.call("query-spare-coverage")
        self.assertEqual((coverage["borrowable"], coverage["spares"]["lent"]), (0, 9))
        with self.assertRaises(ServiceError) as failed:
            self.call("checkout-spare-machines",
                      {"receipt": "loan-2", "borrower": "east-yard", "lent_at": AT + 21, "count": 1})
        self.assertEqual(failed.exception.code, "spare_shortage")

    def test_held_and_unknown_machines_cannot_be_checked_out(self):
        self.register_spares(3)
        self.call("reserve-spare-machines", {"count": 2})
        for serials in (["SP-02"], ["SP-99"]):
            with self.assertRaises(ServiceError) as failed:
                self.call("checkout-spare-machines",
                          {"receipt": "loan-x", "borrower": "east-yard", "lent_at": AT, "serials": serials})
            self.assertEqual(failed.exception.code, "machine_unavailable")
        loan = self.call("checkout-spare-machines",
                         {"receipt": "loan-y", "borrower": "east-yard", "lent_at": AT, "serials": ["SP-03"]})
        self.assertEqual(loan["serials"], ["SP-03"])

    def test_checkout_receipt_replays_and_conflicts(self):
        self.register_spares(5)
        data = {"receipt": "loan-1", "borrower": "east-yard", "lent_at": AT, "count": 2}
        first = self.call("checkout-spare-machines", data)
        again = self.call("checkout-spare-machines", data)
        self.assertEqual(again, first)
        with self.assertRaises(ServiceError) as failed:
            self.call("checkout-spare-machines", data | {"count": 3})
        self.assertEqual(failed.exception.code, "receipt_conflict")
        _, replayed = self.app.dispatch("checkout-spare-machines", data, "request-9")
        self.assertFalse(replayed)
        _, replayed = self.app.dispatch("checkout-spare-machines", data, "request-9")
        self.assertTrue(replayed)

    def test_unknown_loan_receipt_is_a_404(self):
        with self.assertRaises(ServiceError) as failed:
            self.call("inspect-spare-loan", {"receipt": "missing"})
        self.assertEqual(failed.exception.status, 404)


class SupplementTests(Workbench):
    def prepare(self, spares=45, hold=36, lend=4):
        self.load_venue()
        self.register_spares(spares)
        self.call("reserve-spare-machines", {"count": hold})
        loan = self.call("checkout-spare-machines",
                         {"receipt": "loan-1", "borrower": "east-yard", "lent_at": AT + 20, "count": lend})
        return loan

    def test_late_complete_records_resolve_the_actual_loss(self):
        self.prepare()
        result = self.call("record-missing-machines", {"records": supplement_sheet()})
        # 晚到的完整机号记录认清实缺
        self.assertEqual(result["superseded"], 20)
        self.assertEqual((result["min_missing"], result["max_missing"], result["actual_missing"]), (38, 38, 38))
        self.assertTrue(result["hold_adjusted"])
        coverage = self.call("query-spare-coverage")
        # 其余按实缺留机
        self.assertEqual((coverage["spares"]["held"], coverage["needed"]), (38, 38))
        self.assertEqual(coverage["shortfall"], 0)

    def test_lent_orders_stay_valid_and_released_spares_can_be_checked_out(self):
        loan = self.prepare()
        self.call("record-missing-machines", {"records": supplement_sheet()})
        # 已借出的照单有效
        inspected = self.call("inspect-spare-loan", {"receipt": "loan-1"})
        self.assertEqual(inspected["serials"], loan["serials"])
        self.assertEqual((inspected["status"], inspected["valid"]), ("lent", True))
        coverage = self.call("query-spare-coverage")
        self.assertEqual(coverage["spares"]["lent"], 4)
        # 能借的可签出
        follow = self.call("checkout-spare-machines",
                           {"receipt": "loan-2", "borrower": "east-yard", "lent_at": AT + 40, "count": 3})
        self.assertEqual(follow["count"], 3)
        self.assertEqual(self.call("query-spare-coverage")["borrowable"], 0)

    def test_shortfall_is_queryable_when_the_pool_cannot_cover(self):
        self.load_venue()
        self.register_spares(10)
        self.call("reserve-spare-machines", {"count": 40})
        self.call("record-missing-machines", {"records": supplement_sheet()})
        coverage = self.call("query-spare-coverage")
        # 留不够的能查到差几台
        self.assertEqual((coverage["spares"]["held"], coverage["shortfall"], coverage["covered"]), (10, 28, False))

    def test_supplement_requires_an_open_incomplete_record(self):
        with self.assertRaises(ServiceError) as failed:
            self.call("record-missing-machines",
                      {"records": [row("north", "N9001", True) | {"supersedes": "N1?"}]})
        self.assertEqual(failed.exception.code, "supersede_unknown")
        self.call("record-missing-machines", {"records": [row("north", "N1?", False)]})
        applied = self.call("record-missing-machines",
                            {"records": [row("north", "N9001", True) | {"supersedes": "N1?"}]})
        self.assertEqual(applied["superseded"], 1)
        replay = self.call("record-missing-machines",
                           {"records": [row("north", "N9001", True) | {"supersedes": "N1?"}]})
        self.assertEqual((replay["superseded"], replay["replayed"]), (0, 1))

    def test_partial_supplements_narrow_the_bounds_without_rebalancing(self):
        self.load_venue()
        self.register_spares(45)
        self.call("reserve-spare-machines", {"count": 40})
        first = [entry for entry in supplement_sheet() if entry["zone"] == "north"]
        result = self.call("record-missing-machines", {"records": first})
        self.assertFalse(result["hold_adjusted"])
        # 北区补齐后，剩余残缺机号不再跨区重合，两数收窄到 40，但实缺仍未认清
        self.assertEqual((result["min_missing"], result["max_missing"]), (40, 40))
        self.assertIsNone(result["actual_missing"])
        self.assertEqual(self.call("query-spare-coverage")["spares"]["held"], 40)


class ScenarioTests(Workbench):
    def test_stocktake_demo_plays_against_real_actions(self):
        results = play(self.app, load_steps(FIXTURE_DIRECTORY / "stocktake-demo.json"))
        self.assertEqual(results["passed"], 18)


class ConcurrentStocktake(unittest.TestCase):
    """两区各20条，补录和查询并发时持续应答，95% 的查询不超过 100 毫秒。"""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / "live.sqlite3", configure, ACTIONS, REPLAY_ACTIONS)
        records = []
        for zone, prefix in (("north", "N"), ("south", "S")):
            records += [row(zone, f"{prefix}{1000+i}", True) for i in range(10)]
            records += [row(zone, f"{prefix}{i}?", False) for i in range(1, 11)]
        self.app.dispatch("record-missing-machines", {"records": records})
        self.app.dispatch("register-spare-machines",
                          {"registered_at": AT, "serials": [f"SP-{i:02d}" for i in range(1, 41)]})
        self.app.dispatch("reserve-spare-machines", {"count": 40})
        self.api = ApiServer(("127.0.0.1", 0), self.app)
        self.addCleanup(self.api.server_close)
        worker = Thread(target=self.api.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.api.shutdown)

    def request(self, action, payload):
        conn = HTTPConnection(*self.api.server_address, timeout=10)
        try:
            conn.request("POST", f"/v1/actions/{action}", json.dumps(payload),
                         {"Content-Type": "application/json"})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def supplement(self, zone, index):
        payload = {"records": [row(zone, f"{zone[0].upper()}9{index:03d}", True, AT + 60)
                               | {"supersedes": f"{zone[0].upper()}{index}?"}]}
        status, body = self.request("record-missing-machines", payload)
        self.assertEqual(status, 200, body)
        return body

    def measure(self, roundtrip):
        latencies = []
        for offset in (0, 10, 20, 30, 0):
            started = time.perf_counter()
            status, body = roundtrip(offset)
            latencies.append(time.perf_counter() - started)
            self.assertEqual(status, 200, body)
            self.assertIn("min_missing", body["result"])
        return latencies

    def test_queries_stay_fast_while_supplements_arrive(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            writers = [pool.submit(lambda z=zone: [self.supplement(z, i) for i in range(1, 11)])
                       for zone in ("north", "south")]

            def page(offset):
                return self.request("query-missing-machines", {"limit": 5, "offset": offset})

            def cover(_):
                return self.request("query-spare-coverage", {})

            readers = [pool.submit(self.measure, page) for _ in range(2)]
            readers += [pool.submit(self.measure, cover) for _ in range(2)]
            latencies = [latency for reader in readers for latency in reader.result()]
            for writer in writers:
                writer.result()
        # 持续应答：全部查询 HTTP 200；95% 的查询不超过 100 毫秒
        self.assertEqual(len(latencies), 20)
        ordered = sorted(latencies)
        p95 = ordered[math.ceil(0.95 * len(ordered)) - 1]
        self.assertLess(p95, 0.1, f"p95 query latency {p95 * 1000:.1f}ms exceeds 100ms")
        status, body = self.request("query-missing-machines", {"limit": 100})
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["actual_missing"], 40)


if __name__ == "__main__":
    unittest.main()
