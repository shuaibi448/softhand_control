"""Pure-numpy tests for the depth probe fitting helpers; no torch or model involved."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from tools.depth_probe import fit_affine, median_raw_from_values, parse_points, sample_raw


def test_fit_affine_recovers_generator():
    a_true, b_true = 520.0, 90.0
    measured = np.array([300.0, 420.0, 500.0, 640.0, 810.0])
    raws = ((measured - b_true)/a_true).tolist()
    a, b, report = fit_affine(raws, measured.tolist())
    assert abs(a - a_true) < 1e-6
    assert abs(b - b_true) < 1e-6
    assert report['rms_mm'] < 1e-6
    assert 'leave_one_out_max_abs_err_mm' in report


def test_fit_affine_exact_with_two_points():
    a, b, report = fit_affine([0.5, 1.0], [500.0, 300.0])
    predicted = a*np.array([0.5, 1.0]) + b
    assert np.allclose(predicted, [500.0, 300.0])
    assert 'leave_one_out_max_abs_err_mm' not in report


def test_fit_affine_rejects_bad_input():
    with pytest.raises(ValueError):
        fit_affine([0.5], [500.0])
    with pytest.raises(ValueError):
        fit_affine([0.5, float('nan')], [500.0, 300.0])
    with pytest.raises(ValueError):
        fit_affine([0.5, 1.0], [500.0, -300.0])


def test_median_ignores_outlier():
    assert abs(median_raw_from_values([1.0, 1.0, 50.0, 1.0]) - 1.0) < 1e-9
    assert abs(median_raw_from_values([2.0, 2.0, 2.0]) - 0.5) < 1e-9


def test_sample_raw_rejects_bad_pixels():
    relative = np.full((10, 10), 2.0, np.float32)
    relative[5, 5] = 0.0
    assert abs(sample_raw(relative, 5, 5) - 0.5) < 1e-6
    with pytest.raises(ValueError):
        sample_raw(relative, 20, 5)


def test_parse_points_validation(tmp_path: Path):
    good = tmp_path / 'points.json'
    good.write_text(json.dumps({'points': [
        {'pixel': [10, 20], 'measured_mm': 480},
        {'pixel': [30, 40], 'measured_mm': 610}]}), encoding='utf-8')
    points = parse_points(str(good))
    assert points[0]['pixel'] == [10, 20] and points[1]['measured_mm'] == 610.0
    bad = tmp_path / 'bad.json'
    bad.write_text(json.dumps({'points': [{'pixel': [10], 'measured_mm': 480}]}), encoding='utf-8')
    with pytest.raises(ValueError):
        parse_points(str(bad))
