from custom_components.climatiq.inference import PlantEstimator


def sample(estimator, at, power, heating=True, **kwargs):
    return estimator.update(
        at,
        power_w=power,
        power_at=at,
        heating=heating,
        running=kwargs.get("running"),
        defrost=kwargs.get("defrost"),
        rate=kwargs.get("rate"),
        humidity_known=kwargs.get("humidity_known", True),
    )


def test_no_information_is_unknown_and_not_zero():
    result = PlantEstimator().update(
        100,
        power_w=None,
        power_at=None,
        heating=None,
        running=None,
        defrost=None,
        rate=None,
        humidity_known=False,
    )
    assert result["compressor_state"] == "uncertain"
    assert result["defrost_state"] == "uncertain"
    assert result["observed_minutes"] is None
    assert result["duty_fraction"] is None
    assert result["estimated_starts"] is None


def test_sensor_truth_wins_and_defrost_is_explicit():
    estimator = PlantEstimator()
    result = sample(estimator, 0, None, running=True, defrost=True)
    assert result["compressor_source"] == "sensor"
    assert result["defrost_source"] == "sensor"
    assert result["defrost_state"] == "active"


def test_relative_power_works_at_different_scales_but_not_constant_data():
    estimator = PlantEstimator()
    for at in (0, 60):
        result = sample(estimator, at, 100, heating=False)
    for at in (120, 180):
        result = sample(estimator, at, 500, heating=True)
    assert result["compressor_state"] == "running"
    constant = PlantEstimator()
    for at in (0, 60):
        result = sample(constant, at, 400, heating=False)
    for at in (120, 180):
        result = sample(constant, at, 400, heating=True)
    assert result["compressor_state"] == "uncertain"


def test_shared_unit_start_and_confirmed_short_cycle_only():
    estimator = PlantEstimator(short_cycle_minutes=10)
    sample(estimator, 0, 100, heating=False)
    sample(estimator, 60, 100, heating=False)
    sample(estimator, 120, 500, heating=True)
    sample(estimator, 180, 500, heating=True)
    # Calibration is a partial run. Count the following complete cycle only.
    sample(estimator, 240, 100, heating=False)
    running = sample(estimator, 300, 500, heating=True)
    assert running["estimated_starts"] == 1
    sample(estimator, 420, 500, heating=True)
    stopped = sample(estimator, 480, 100, heating=False)
    assert stopped["estimated_short_cycles"] == 1


def test_dropout_does_not_create_runtime_or_short_cycle_gap():
    estimator = PlantEstimator()
    first = sample(estimator, 0, None, running=True)
    second = sample(estimator, 60, None, running=None)
    after_gap = estimator.update(
        3600,
        power_w=None,
        power_at=None,
        heating=None,
        running=None,
        defrost=None,
        rate=None,
        humidity_known=True,
    )
    assert first["estimated_starts"] == 0
    assert second["observed_minutes"] == 1
    assert after_gap["observed_minutes"] == 1
    assert after_gap["estimated_short_cycles"] == 0


def test_defrost_possible_needs_heating_sustained_run_and_weather_rate():
    estimator = PlantEstimator()
    sample(estimator, 0, 100, heating=False)
    sample(estimator, 60, 100, heating=False)
    for at in range(120, 46 * 60 + 1, 60):
        power = 500 if at < 45 * 60 else 120
        possible = sample(estimator, at, power, heating=True, rate=2)
    assert possible["defrost_state"] == "possible"
    assert possible["expected_defrost_next_hour"] is not None
    uncertain = sample(estimator, 46 * 60 + 60, 120, heating=True, rate=None)
    assert uncertain["expected_defrost_next_hour"] is None


def test_repeated_low_plateau_learns_without_switching_heads_off():
    # A quiet inverter after a high-power spell is still well above idle.
    for scale in (0.25, 1, 10):
        model = PlantEstimator()
        readings = (
            [400] * 8
            + [70] * 4
            + [500] * 5
            + [70] * 4
            + [420] * 10
            + [1900] * 12
            + [370] * 400
        )
        for i, power in enumerate(readings):
            result = sample(model, 30 * i, power * scale, rate=0)
            if i == 11:
                assert result["compressor_state"] == "uncertain"
            if i == 20:
                assert result["compressor_state"] == "idle"
        assert result["compressor_state"] == "running"
        assert result["estimated_short_cycles"] == 0
        assert result["observed_minutes"] == 60
        assert result["expected_defrost_next_hour"] == 0


def test_repeated_single_report_does_not_calibrate_or_support_forecast():
    model = PlantEstimator()
    for t in range(0, 3601, 30):
        result = model.update(
            t,
            power_at=0,
            power_w=9,
            running=None,
            heating=False,
            defrost=None,
            rate=0.4,
            humidity_known=True,
        )
    assert result["compressor_state"] == "uncertain"
    assert result["expected_defrost_next_hour"] is None
    for t in range(3630, 4600, 30):
        assert sample(model, t, 600)["compressor_state"] == "uncertain"


def test_measured_run_without_meter_and_partial_window():
    model = PlantEstimator()
    for t in range(0, 5401, 30):
        r = sample(model, t, None, running=True, rate=0.4)
        if t < 2700:
            assert r["expected_defrost_next_hour"] is None
    assert r["expected_defrost_next_hour"] == 0.4
    assert r["observed_minutes"] == 60
    assert r["defrost_state"] == "uncertain"
    assert sample(model, 5430, None, rate=0.4)["expected_defrost_next_hour"] is None
    assert (
        sample(model, 5460, None, running=True, heating=False, rate=0.4)[
            "expected_defrost_next_hour"
        ]
        is None
    )


def test_no_short_cycle_for_partial_run_at_start_or_after_gap():
    model = PlantEstimator()
    for t, on in [
        (0, True),
        (60, False),
        (120, True),
        (540, False),
        (570, True),
        (600, None),
        (630, True),
        (660, False),
    ]:
        result = sample(model, t, None, running=on)
    assert result["estimated_short_cycles"] == 0
    assert result["estimated_starts"] == 2


def test_warm_or_extended_drop_and_mixed_modes_are_not_defrost():
    for rate in (0, 0.4):
        model = PlantEstimator()
        for i in range(32):
            sample(model, 30 * i, 20 if i < 2 else 600, heating=i >= 2, rate=rate)
        drop = sample(model, 960, 20, rate=rate)
        assert drop["defrost_state"] == ("possible" if rate else "inactive")
        for t in range(990, 1321, 30):
            r = sample(model, t, 20, rate=rate)
        assert r["compressor_state"] == "idle"
        assert r["defrost_state"] == "inactive"
        assert (
            sample(model, 1350, 600, heating=None, rate=rate)["compressor_state"]
            == "uncertain"
        )
