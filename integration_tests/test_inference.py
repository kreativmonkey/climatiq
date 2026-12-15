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
    running = sample(estimator, 180, 500, heating=True)
    assert running["estimated_starts"] == 1
    stopped = sample(estimator, 180 + 5 * 60, 100, heating=False)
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
