from copy import deepcopy

import pytest

from object_grasp.pose_replay import PoseReplay


@pytest.fixture
def pose_doc():
    mount = dict(from_frame='palm_camera', to_frame='tool', unit='mm', translation=[100, 0, 0],
                 rotation=[[0, -1, 0], [1, 0, 0], [0, 0, 1]])
    pose = dict(from_frame='tool', to_frame='base', unit='m', translation=[0, .2, .3],
                rotation=[[1, 0, 0], [0, 0, -1], [0, 1, 0]])
    return dict(
        source='TEST_ONLY', tool_frame='tool', base_frame='base', pose_clock='arm',
        clock_relation=dict(from_clock='recording_received_monotonic', to_clock='arm',
                            offset_s=10, max_delta_ms=50),
        camera_to_tool=dict(palm=mount),
        poses=[dict(pose, time_s=11), dict(pose, time_s=11.02)],
        observations=[dict(role='palm', frame=1, frame_id='palm_camera', point=[1, 2, 3], unit='cm')],
    )


def evaluate(doc, received=1.015, *, role='palm', frame=1):
    return PoseReplay(doc, dict(palm=range(3), elbow=range(3))).evaluate(role, frame, received)


def test_pose_replay_applies_camera_mount_then_tool_pose_using_nearest(pose_doc):
    result = evaluate(pose_doc)
    assert result['in_tool_mm'] == [80, 10, 30]
    assert result['in_base_mm'] == [80, 170, 310]
    assert result['delta_ms'] == pytest.approx(5)
    assert result['pose_index'] == 1
    assert result['pose'] == pose_doc['poses'][1]
    assert [result[key] for key in ('from_frame', 'tool_frame', 'to_frame', 'unit')] == [
        'palm_camera', 'tool', 'base', 'mm',
    ]
    assert '缺少相机三维观测' in evaluate(pose_doc, role='elbow')['reason']


@pytest.mark.parametrize(('field', 'reason'), [
    ('clock', '时钟关系未知'),
    ('empty', '缺少臂位姿样本'),
    ('unit', '相机观测单位不明'),
    ('reverse', '相机安装关系方向不符'),
    ('rotation', '右手系正交旋转矩阵'),
])
def test_pose_replay_reports_blocking_input(pose_doc, field, reason):
    doc = deepcopy(pose_doc)
    if field == 'clock':
        doc['clock_relation']['to_clock'] = 'some_other_clock'
    elif field == 'empty':
        doc['poses'] = []
    elif field == 'unit':
        doc['observations'][0].pop('unit')
    elif field == 'reverse':
        doc['camera_to_tool']['palm'].update(from_frame='tool', to_frame='palm_camera')
    else:
        doc['poses'][1]['rotation'][0][0] = -1
    result = evaluate(doc)
    assert reason in result['reason']
    assert 'in_base_mm' not in result


def test_pose_replay_reports_nearest_sample_outside_window(pose_doc):
    result = evaluate(pose_doc, received=2.)
    assert result['pose_index'] == 1
    assert result['delta_ms'] == pytest.approx(-980)
    assert '超出允许时间差' in result['reason']
    assert 'in_base_mm' not in result


@pytest.mark.parametrize(('sample_time', 'delta_ms', 'within_limit'), [
    (1.01, 10, True),
    (0.99, -10, True),
    (1.010001, 10.001, False),
    (0.989999, -10.001, False),
])
def test_pose_replay_includes_both_tolerance_boundaries(pose_doc, sample_time, delta_ms, within_limit):
    pose_doc['clock_relation'].update(offset_s=0, max_delta_ms=10)
    pose_doc['poses'] = [dict(pose_doc['poses'][0], time_s=sample_time)]
    result = evaluate(pose_doc, received=1.)

    assert result['pose_index'] == 0
    assert result['pose_time_s'] == result['pose']['time_s'] == sample_time
    assert result['received_s'] == result['query_s'] == 1.
    if within_limit:
        assert result.get('in_base_mm') == [80, 170, 310], result
        assert 'reason' not in result
    else:
        assert '超出允许时间差' in result['reason']
        assert 'in_base_mm' not in result
    assert result['delta_ms'] == pytest.approx(delta_ms)


@pytest.mark.parametrize(('later_time', 'expected_index', 'expected_x'), [
    (1.001, 0, 80),
    (1.000999, 1, 81),
])
def test_pose_replay_prefers_earlier_only_when_equidistant(pose_doc, later_time, expected_index, expected_x):
    pose_doc['clock_relation'].update(offset_s=0, max_delta_ms=10)
    pose_doc['poses'][0]['time_s'] = .999
    pose_doc['poses'][1].update(time_s=later_time, translation=[.001, .2, .3])
    result = evaluate(pose_doc, received=1.)

    assert result['pose_index'] == expected_index, result
    assert result['in_base_mm'] == [expected_x, 170, 310]
    assert result['delta_ms'] == pytest.approx(-1 if expected_index == 0 else .999)


@pytest.mark.parametrize(('sample_time', 'delta_ms'), [
    (.3, 0),
    (.30000000000000004, 4e-14),
    (.29999999999999993, -7e-14),
])
def test_pose_replay_zero_tolerance_with_clock_offset(pose_doc, sample_time, delta_ms):
    pose_doc['clock_relation'].update(offset_s=.2, max_delta_ms=0)
    pose_doc['poses'] = [dict(pose_doc['poses'][0], time_s=sample_time)]
    result = evaluate(pose_doc, received=.1)

    assert (result['received_s'], result['offset_s'], result['pose_time_s']) == (.1, .2, sample_time)
    if delta_ms:
        assert '超出允许时间差' in result['reason']
        assert 'in_base_mm' not in result
    else:
        assert result.get('in_base_mm') == [80, 170, 310], result
        assert 'reason' not in result
    assert result['query_s'] == .3
    assert result['delta_ms'] == pytest.approx(delta_ms, abs=0)
