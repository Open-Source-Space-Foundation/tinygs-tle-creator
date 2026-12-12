"""score_fits: along-track scoring of past fits against a newer CelesTrak TLE."""

import csv
import json
import math
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import helpers  # noqa: F401  (puts tinygs_tle on the import path)
from fit_tle import make_tle, parse_ref
from test_fit_and_celestrak import ISS_L1, ISS_L2

SCRIPT = Path(__file__).resolve().parents[1] / "tinygs_tle" / "score_fits.py"


def epoch(l1, l2):
    s = parse_ref(l1, l2)
    return datetime(2000, 1, 1, 12, tzinfo=timezone.utc) + timedelta(
        days=s.jdsatepoch + s.jdsatepochF - 2451545.0
    )


def write_fit(root, name, dM, data_end):
    d = root / name
    d.mkdir(parents=True)
    ref = parse_ref(ISS_L1, ISS_L2)
    l1, l2 = make_tle(ISS_L1, ISS_L2, ref, {"dM": dM})
    (d / "69795-doppler.tle").write_text(f"FIT\n{l1}\n{l2}\n")
    (d / "ref.tle").write_text(f"{ISS_L1}\n{ISS_L2}\n")
    (d / "fit_report.json").write_text(
        json.dumps({"data_span_utc": ["", data_end.isoformat()]})
    )


class ScoreFits(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.truth = self.root / "truth.tle"
        self.truth.write_text(f"{ISS_L1}\n{ISS_L2}\n")
        self.t = epoch(ISS_L1, ISS_L2)

    def tearDown(self):
        self._tmp.cleanup()

    def run_score(self):
        subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--fits-root",
                str(self.root / "fits"),
                "--truth",
                str(self.truth),
            ],
            check=True,
            capture_output=True,
        )
        with (self.root / "fits" / "score.tsv").open() as f:
            return list(csv.DictReader(f, delimiter="\t"))

    def test_a_fit_ahead_of_truth_scores_its_offset_and_the_reference_scores_zero(self):
        # dM of 1 degree is 1/360 of a ~92.5 min orbit: about 15.4 s ahead.
        write_fit(
            self.root / "fits", "a", math.radians(1.0), self.t - timedelta(days=1)
        )
        (row,) = self.run_score()
        period_s = 86400.0 / 15.48933372
        self.assertAlmostEqual(float(row["fit_s"]), period_s / 360.0, delta=0.5)
        self.assertEqual(float(row["ref_s"]), 0.0)
        self.assertEqual(row["age_h"], "24.0")

    def test_a_fit_whose_data_ends_after_the_truth_epoch_is_not_scored(self):
        write_fit(self.root / "fits", "late", 0.0, self.t + timedelta(hours=1))
        self.assertEqual(self.run_score(), [])

    def test_a_second_run_with_the_same_truth_adds_no_rows(self):
        write_fit(self.root / "fits", "a", 0.0, self.t - timedelta(days=1))
        self.run_score()
        self.assertEqual(len(self.run_score()), 1)


if __name__ == "__main__":
    unittest.main()
