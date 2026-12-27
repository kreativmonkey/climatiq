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


def test_dips_minutes_apart_are_cycling_and_not_defrost():
    model = PlantEstimator()
    at = 0
    for _ in range(3):
        at += 60
        sample(model, at, 20, heating=False)

    def spell(minutes, power):
        nonlocal at
        for _ in range(minutes):
            at += 60
            result = sample(model, at, power, rate=0.5)
        return result

    spell(60, 500)
    # The first dip after a long run may be a defrost. A dip five minutes
    # after that one ended cannot be another.
    assert spell(4, 20)["defrost_state"] == "possible"
    spell(5, 500)
    assert spell(4, 20)["compressor_state"] == "idle"
    before = spell(5, 500)["estimated_short_cycles"]
    assert spell(4, 20)["estimated_short_cycles"] == before + 1
    # A later dip after ten minutes of operation is ambiguous again.
    spell(30, 500)
    assert spell(4, 20)["defrost_state"] == "possible"


def modulating_day(model, scale=1):
    """Hours at varying output without one stop, then six real cycles."""
    readings = [700] * 40
    for _ in range(4):
        readings += [1500] * 20 + [900] * 6 + [600] * 4 + [450] * 4 + [310] * 30
    readings += ([310] * 10 + [410] * 2) * 20
    for i, power in enumerate(readings):
        yield "modulating", sample(model, 30 * i, power * scale, rate=0.5)
    at = 30 * len(readings)
    for power in ([60] * 6 + [450] * 2 + [800] * 14) * 6:
        yield "cycling", sample(model, at, power * scale, rate=0.5)
        at += 30


def test_minimum_output_is_no_stop_but_a_real_one_still_is():
    for scale in (0.25, 1, 10):
        results = list(modulating_day(PlantEstimator(), scale))
        steady = [r for phase, r in results if phase == "modulating"]
        assert not steady[-1]["estimated_starts"]
        assert all(r["compressor_state"] != "idle" for r in steady)
        assert all(r["defrost_state"] != "possible" for r in steady)
        cycling = [r for phase, r in results if phase == "cycling"]
        assert 4 <= cycling[-1]["estimated_starts"] <= 6
        assert cycling[-1]["compressor_state"] == "running"


def test_known_standby_needs_no_clear_drop():
    # Power measured while switched off is standby, even close to a low load.
    model = PlantEstimator()
    for at in (0, 60):
        sample(model, at, 100, heating=False)
    for at in range(120, 420, 60):
        result = sample(model, at, 180)
    assert result["compressor_state"] == "running"
    assert sample(model, 420, 100)["compressor_state"] == "idle"


def test_high_standby_does_not_latch_on_running():
    """Without standby measured while off, a small drop stays ambiguous."""
    model, idle = PlantEstimator(), []
    calibration = ([800] * 20 + [100] * 8) * 3
    calibration += [800] * 20 + [400] * 4 + [250] * 2 + [190] * 20
    cycles = ([100] * 8 + [190] * 8) * 12
    for i, power in enumerate(calibration + cycles):
        result = sample(model, 30 * i, power, rate=0.5)
        if i >= len(calibration) and power == 100:
            idle.append(result["compressor_state"])
    # Only the reports right at a stop may still belong to the run.
    assert idle.count("running") <= len(idle) / 4


def test_short_cycles_at_minimum_output_after_high_load_are_counted():
    """The learned load still reflects the high output when the cycling starts."""
    model, before = PlantEstimator(), None
    calibration = ([1500] * 60 + [67] * 16) * 3 + [1500] * 340
    cycles = ([67] * 10 + [600] * 2 + [345] * 10) * 12
    for i, power in enumerate(calibration + cycles):
        result = sample(model, 30 * i, power, rate=0.5)
        if i == len(calibration) - 1:
            before = result["estimated_short_cycles"]
    assert result["estimated_short_cycles"] - before >= 9
