from pathlib import Path
import re

import pytest
from playwright.sync_api import expect, sync_playwright

SCRIPT = Path(__file__).with_name("climatiq-card.js")
if not SCRIPT.is_file():
    SCRIPT = (
        Path(__file__).resolve().parents[1]
        / "custom_components/climatiq/climatiq-card.js"
    )


@pytest.fixture
def page():
    with sync_playwright() as session:
        browser = session.chromium.launch()
        page = browser.new_page(viewport={"width": 360, "height": 850})
        page.set_content(
            """<html lang="de"><style>
          body {background:#f1f3f5; font:16px Arial; --primary-text-color:#1d252b;
          --secondary-text-color:#52606b; --divider-color:#dbe0e6; --primary-color:#0079ac;}
          </style><climatiq-card></climatiq-card></html>"""
        )
        page.add_script_tag(path=str(SCRIPT))
        page.evaluate("""() => {
          window.calls=[];
          window.card=document.querySelector("climatiq-card");
          const sensor = {entity_id:"sensor.room",state:"within",attributes:{
            system_name:"System",climatiq_system:"abc",climate_entity:"climate.living",
            min_c:21.5,max_c:23,room_c:22.3,humidity_missing:true,defrost_per_hour:0.29}};
          const unit = {state:"heat",attributes:{friendly_name:"Wohnzimmer", temperature:23,
            min_temp:16,max_temp:24,target_temp_step:0.5,supported_features:1}};
          window.hass={states:{"sensor.room":sensor,"climate.living":unit},language:"de",
            config:{unit_system:{temperature:"°C"}},
            callService:async(...args)=>{window.calls.push(args)}};
          window.update = (state, attributes) => {
            hass.states["climate.living"]={...unit,state,attributes:{...unit.attributes,...attributes}};
            card.hass={...hass,states:{...hass.states}};
          };
          card.setConfig({entity:"sensor.room"});
          card.hass={...hass,states:{...hass.states}};
          card.shadowRoot.querySelector("ha-card").style="display:block;background:white;border-radius:12px";
          card.addEventListener("hass-more-info",event=>window.opened=event.detail.entityId);
        }""")
        yield page
        browser.close()


def test_room_control(page):
    assert "22,3 °C" in page.locator("#room").inner_text()
    page.locator(".summary").click()
    assert page.evaluate("calls") == []
    assert page.locator("#details").is_visible()
    expect(page.locator("dialog#details")).to_have_attribute("open", "")
    assert page.locator("#details").evaluate("dialog => dialog.matches(':modal')")
    page.locator("#forecast").click()
    assert page.locator("#humidity").is_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.locator("#plus").click()
    assert page.evaluate("calls") == [
        [
            "climate",
            "set_temperature",
            {"entity_id": "climate.living", "temperature": 23.5},
        ]
    ]
    page.evaluate("update('heat',{temperature:24})")
    assert page.locator("#plus").get_attribute("aria-disabled") == "true"
    assert page.evaluate("card.shadowRoot.activeElement.id") == "plus"
    page.locator("#more").click()
    assert page.evaluate("opened") == "climate.living"
    page.keyboard.press("Escape")
    expect(page.locator("#details")).not_to_be_visible()
    expect(page.locator(".summary")).to_be_focused()


@pytest.mark.parametrize("control,kind", [("plus", "too_cold"), ("minus", "too_warm")])
def test_feedback_after_adjustment_requires_confirmation(page, control, kind):
    page.locator(".summary").click()
    page.locator("#" + control).click()
    assert len(page.evaluate("calls")) == 1
    assert page.evaluate("calls[0].slice(0,2)") == ["climate", "set_temperature"]
    page.locator("#confirmReason").click()
    assert page.evaluate("calls[1]") == [
        "climatiq",
        "feedback",
        {"entity_id": "sensor.room", "feedback": kind},
    ]
    expect(page.locator("#confirmReason")).not_to_be_visible()
    page.locator("#" + control).click()
    page.keyboard.press("Escape")
    page.locator(".summary").click()
    expect(page.locator("#confirmReason")).not_to_be_visible()
    assert len(page.evaluate("calls")) == 3


def test_limits_errors_and_dashboard(page):
    page.locator(".summary").click()
    for mode, attributes in [
        ("off", {}),
        ("heat", {"target_temp_step": None}),
        ("heat", {"supported_features": 0}),
    ]:
        page.evaluate("args => update(...args)", [mode, attributes])
        page.evaluate("card.shadowRoot.getElementById('plus').click()")
    assert page.evaluate("calls") == []
    page.evaluate("""() => {
        hass.callService=async()=>{throw new Error()};
        update('cool',{friendly_name:'<b>Kitchen</b>'});
    }""")
    assert not page.locator("#defrost").is_visible()
    assert page.locator("#name").inner_text() == "<b>Kitchen</b>"
    page.locator("#minus").click()
    assert "nicht gesetzt" in page.locator("#feedback").inner_text()
    result = page.evaluate("""async() => {
        const strategy=customElements.get("ll-strategy-dashboard-climatiq");
        const sensor=hass.states['sensor.room'];
        for(const [name,system] of [['bed','abc'],['loft','xyz']]){
          hass.states['sensor.'+name]={...sensor,entity_id:'sensor.'+name,
          attributes:{...sensor.attributes,climate_entity:'climate.'+name,climatiq_system:system}};
        }
        return await strategy.generate({},hass);
    }""")
    assert [len(view["cards"]) for view in result["views"]] == [3, 2]
    assert result["views"][0]["cards"][0]["type"] == "custom:climatiq-system-card"
    assert result["views"][1]["cards"][1] == {
        "type": "custom:climatiq-card",
        "entity": "sensor.loft",
        "show_defrost": False,
    }


def test_system_card(page):
    page.evaluate("""() => {
        const sensor=hass.states["sensor.room"];
        sensor.attributes.outdoor_c=3;
        hass.states["sensor.bed"]={...sensor, entity_id:"sensor.bed",state:"below",
            attributes:{...sensor.attributes,climate_entity:"climate.bed"}};
        const overview=document.createElement("climatiq-system-card");
        overview.setConfig({entity:"sensor.room"});
        overview.hass=hass;
        card.before(overview);
    }""")
    overview = page.locator("climatiq-system-card")
    assert "1 von 2" in overview.locator("#summary").inner_text()
    assert "0,29" in overview.locator("#estimate").inner_text()
    assert overview.locator("#humidity").inner_text() == "—"
    page.evaluate("card.hass={...hass,states:{...hass.states}}")
    page.locator("climatiq-card .summary").click()
    expect(page.locator("climatiq-card #forecast")).not_to_be_visible()
    page.keyboard.press("Escape")
    page.evaluate("""() => {
        const system=document.querySelector("climatiq-system-card");
        system.setConfig({entity:"sensor.room",show_defrost:false});
    }""")
    expect(overview.locator("#estimate")).not_to_be_visible()
    assert page.evaluate("calls") == []


def test_ha_language_wins_and_system_options_apply(page):
    overview = system_metrics(page, metrics={"power": "340"})
    page.evaluate("""() => {
        for(const target of [card,overview]) {
          target.setConfig({entity:"sensor.room",language:"de",show_metrics:false});
          target.hass={...hass,locale:{language:"en-GB"}};
        }
    }""")
    expect(overview.locator("#metrics")).not_to_be_visible()
    expect(overview.locator("#summary")).to_contain_text("1 of 1")
    expect(page.locator("climatiq-card #status")).to_have_text("Within comfort band")
    page.locator("climatiq-card .summary").click()
    expect(page.locator("#feeling")).to_have_text("How does it feel?")
    page.evaluate("card.hass={...hass,locale:{language:'de-DE'}}")
    expect(page.locator("#feeling")).to_have_text("Wie fühlt es sich an?")


def test_multisplit_device_without_visible_siblings(page):
    page.evaluate("""() => {
        card.hass={...hass,entities:{'sensor.room':{device_id:'x'}},
          devices:{x:{model:'Multi-Split'}}};
    }""")
    page.locator(".summary").click()
    expect(page.locator("#forecast")).not_to_be_visible()


def automation(page, state, pause="2026-12-15T18:30:00+01:00"):
    page.evaluate(
        """([state, pause]) => {
        const sensor=hass.states['sensor.room'];
        hass.states['sensor.room']={...sensor, attributes:{...sensor.attributes,
          automation_state:state, pause_until:pause, native_control:true}};
        card.hass={...hass,states:{...hass.states}};
    }""",
        [state, pause],
    )


@pytest.mark.parametrize("language", ["de", "en"])
def test_feedback_without_controller(page, language):
    page.evaluate(
        """language => {
        delete hass.states['climate.living'];
        hass.locale={language};
        card.hass={...hass,states:{...hass.states}};
    }""",
        language,
    )
    automation(page, "disconnected")
    page.locator(".summary").click()
    labels = (
        ["Zu kühl", "Zu warm", "Angenehm", "Zu laut", "Zugluft"]
        if language == "de"
        else ["Too cold", "Too warm", "Comfortable", "Too loud", "Draft"]
    )
    for kind, label in zip(
        ["too_cold", "too_warm", "comfortable", "too_loud", "draft"], labels
    ):
        button = page.get_by_role("button", name=label, exact=True)
        button.click()
        assert page.evaluate("calls.at(-1)") == [
            "climatiq",
            "feedback",
            {"entity_id": "sensor.room", "feedback": kind},
        ]
        assert (
            "lokal gespeichert" if language == "de" else "stored locally"
        ) in page.locator("#feedback").inner_text()
    assert len(page.evaluate("calls")) == 5
    assert not page.locator("#resume").is_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize("language", ["de", "en"])
@pytest.mark.parametrize("age,minutes", [(300.1, 5), (359, 5), (600, 10), (1800, 30)])
def test_automation_active_last_known_room_reading(page, language, age, minutes):
    page.evaluate(
        """([language, age]) => {
        hass.locale={language};
        hass.states['sensor.room'].attributes.room_sensor_quality={status:'last_known',age_s:age};
    }""",
        [language, age],
    )
    automation(page, "active")
    page.locator(".summary").click()
    expected = (
        f"Automatik: Aktiv · letzter Messwert vor {minutes} min"
        if language == "de"
        else f"Automation: Active · last reading {minutes} min ago"
    )
    expect(page.locator("#automation")).to_have_text(expected)
    assert not page.locator("#resume").is_visible()
    assert page.evaluate("calls") == []
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize("language", ["de", "en"])
@pytest.mark.parametrize("state", ["paused", "blocked", "holding", "disconnected"])
def test_automation_carried_reading_preserves_other_states(page, language, state):
    page.evaluate("language => {hass.locale={language}}", language)
    automation(page, state)
    page.locator(".summary").click()
    original = page.locator("#automation").inner_text()
    page.evaluate("""() => {
        hass.states['sensor.room'].attributes.room_sensor_quality={status:'last_known',age_s:600};
        card.hass={...hass,states:{...hass.states}};
    }""")
    expect(page.locator("#automation")).to_have_text(original)
    assert page.evaluate("calls") == []


@pytest.mark.parametrize(
    "quality",
    [
        None,
        {},
        {"status": "stable", "age_s": 600},
        {"status": "stale", "age_s": 600},
        *(
            {"status": "last_known", "age_s": age}
            for age in [None, True, "600", -1, 300, 1801]
        ),
    ],
)
@pytest.mark.parametrize("language", ["de", "en"])
def test_automation_active_without_valid_carried_age(page, language, quality):
    page.evaluate(
        """([language, quality]) => {
        hass.locale={language};
        hass.states['sensor.room'].attributes.room_sensor_quality=quality;
    }""",
        [language, quality],
    )
    automation(page, "active")
    page.locator(".summary").click()
    expect(page.locator("#automation")).to_have_text(
        "Automatik: Aktiv" if language == "de" else "Automation: Active"
    )


@pytest.mark.parametrize("language", ["de", "en"])
def test_automation_states_and_resume(page, language):
    page.evaluate("language => {hass.locale={language};card.hass={...hass}}", language)
    page.locator(".summary").click()
    for state in ["disconnected", "excluded", "blocked", "active", "unexpected"]:
        automation(page, state)
        assert not page.locator("#resume").is_visible()
        page.evaluate("card.shadowRoot.getElementById('resume').click()")
    assert page.evaluate("calls") == []
    automation(page, "holding")
    expect(page.locator("#automation")).to_contain_text(
        "Halten" if language == "de" else "Holding"
    )
    assert not page.locator("#resume").is_visible()
    automation(page, "paused", None)
    assert page.locator("#resume").get_attribute("aria-disabled") == "true"
    page.evaluate("card.shadowRoot.getElementById('resume').click()")
    assert page.evaluate("calls") == []
    automation(page, "paused")
    page.locator("#resume").click()
    assert page.evaluate("calls") == [
        [
            "climatiq",
            "resume",
            {"entity_id": "sensor.room", "pause_until": "2026-12-15T18:30:00+01:00"},
        ]
    ]
    assert ("bestätigt" if language == "de" else "confirmed") in page.locator(
        "#feedback"
    ).inner_text()
    # A resolved service has no response and does not fabricate sensor attributes.
    assert page.locator("#resume").is_visible()
    page.evaluate(
        "hass.callService=async()=>{throw new Error('offline')}; card.hass=hass"
    )
    page.locator("#resume").click()
    assert ("nicht bestätigt" if language == "de" else "not confirmed") in page.locator(
        "#feedback"
    ).inner_text()
    page.locator('[data-kind="draft"]').click()
    assert ("nicht gespeichert" if language == "de" else "not saved") in page.locator(
        "#feedback"
    ).inner_text()


@pytest.mark.parametrize("action", ["feedback", "resume", "adjust"])
@pytest.mark.parametrize("reject", [False, True])
def test_pending_lock_and_reconfiguration(page, action, reject):
    automation(page, "paused")
    page.locator(".summary").click()
    page.evaluate("""() => {
        hass.callService=(...args)=>{calls.push(args);return new Promise((resolve,reject)=>{
          window.finish=resolve;window.fail=reject;
        })};
        card.hass={...hass};
    }""")
    selector = {
        "feedback": '[data-kind="too_cold"]',
        "resume": "#resume",
        "adjust": "#plus",
    }[action]
    page.locator(selector).click()
    page.evaluate("""() => {
        for(const selector of ['[data-kind="too_warm"]','#resume','#plus','#minus'])
          card.shadowRoot.querySelector(selector).click();
    }""")
    assert len(page.evaluate("calls")) == 1
    page.evaluate("""() => {
        hass.states['sensor.other']={...hass.states['sensor.room'],entity_id:'sensor.other'};
        card.setConfig({entity:'sensor.other'});
    }""")
    assert len(page.evaluate("calls")) == 1
    page.evaluate("reject => reject ? fail(new Error('offline')) : finish()", reject)
    assert not page.locator("#feedback").is_visible()
    # Reconfiguring the card may dismiss its dialog; reopen for the new room.
    if not page.locator("#details").is_visible():
        page.locator(".summary").click()
    page.locator('[data-kind="comfortable"]').click()
    assert page.evaluate("calls.at(-1)") == [
        "climatiq",
        "feedback",
        {"entity_id": "sensor.other", "feedback": "comfortable"},
    ]


def test_preview_is_display_only(page):
    page.locator(".summary").click()
    page.evaluate("""() => {
        hass.states["sensor.room"].attributes.preview_reason="hold";
        hass.states["sensor.room"].attributes.preview_c=21.5;
    }""")
    automation(page, "active")
    assert "21,5 °C" in page.locator("#preview").inner_text()
    assert "23 °C" in page.locator("#target").inner_text()
    assert page.evaluate("calls") == []


def test_feedback_keyboard_and_mobile(page):
    page.set_viewport_size({"width": 320, "height": 700})
    page.locator(".summary").focus()
    page.keyboard.press("Enter")
    dialog = page.locator("dialog#details")
    expect(dialog).to_be_visible()
    box = dialog.bounding_box()
    assert box is not None and box["x"] >= 0
    assert box["x"] + box["width"] <= 320
    assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth")
    button = page.locator('[data-kind="comfortable"]')
    button.focus()
    page.keyboard.press("Space")
    assert page.evaluate("calls.at(-1)[2].feedback") == "comfortable"
    assert page.evaluate("card.shadowRoot.activeElement.dataset.kind") == "comfortable"
    assert button.bounding_box()["height"] >= 44
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.keyboard.press("Escape")
    assert not page.locator("#details").is_visible()
    assert page.evaluate("card.shadowRoot.activeElement.className") == "summary"


def test_native_pause_explained_on_card(page):
    page.evaluate("""() => {
        hass.states['sensor.room'].attributes.native_control=true;
        hass.locale={language:"en"};
    }""")
    automation(page, "active", None)
    page.locator(".summary").click()
    assert "30 minutes" in page.locator("#manual").inner_text()


def shadow(page, state="proposed", target=22.5, step=-0.5, **changes):
    page.evaluate(
        """attributes => {
          const sensor=hass.states['sensor.room'];
          hass.states['sensor.room']={...sensor,attributes:{...sensor.attributes,...attributes}};
          card.hass={...hass,states:{...hass.states}};
        }""",
        {
            "shadow_control": True,
            "shadow_state": state,
            "shadow_setpoint_c": target,
            "shadow_step_c": step,
            **changes,
        },
    )


@pytest.mark.parametrize("language", ["de", "en"])
@pytest.mark.parametrize(
    "state,de,en",
    [
        ("waiting", "Wartet auf Messwerte", "Waiting for readings"),
        ("blocked", "Gesperrt", "Blocked"),
        ("hold", "Sollwert halten", "Hold setpoint"),
        ("proposed", "Änderung vorgeschlagen", "Change proposed"),
        ("unavailable", "Nicht verfügbar", "Unavailable"),
    ],
)
def test_shadow_states_and_target(page, language, state, de, en):
    page.evaluate("language => {hass.locale={language};card.hass={...hass}}", language)
    shadow(
        page, state, None if state in ("waiting", "blocked", "unavailable") else 22.5
    )
    assert not page.locator("#automation").is_visible()
    page.locator(".summary").click()
    text = page.locator("#automation").inner_text()
    assert (de if language == "de" else en) in text
    assert ("Schattenregelung" if language == "de" else "Shadow control") in text
    assert ("Nicht verbunden" if language == "de" else "Not connected") not in text
    if state in ("hold", "proposed"):
        assert ("22,5 °C" if language == "de" else "22.5 °C") in text
    else:
        assert "—" in text
    assert (
        "bleibt unverändert" if language == "de" else "remains unchanged"
    ) in page.locator("#separate").inner_text()
    assert page.locator("#target").inner_text() == "23 °C"
    assert not page.locator("#manual").is_visible()
    assert not page.locator("#resume").is_visible()
    for selector in ("#plus", "#minus"):
        assert page.locator(selector).is_disabled()
        assert page.locator(selector).get_attribute("aria-disabled") == "true"
    assert page.evaluate("calls") == []


@pytest.mark.parametrize("language", ["de", "en"])
def test_shadow_service_bypass_and_feedback(page, language):
    page.evaluate("language => {hass.locale={language};card.hass={...hass}}", language)
    automation(page, "paused")
    shadow(page)
    page.locator(".summary").click()
    page.evaluate("""async () => {
        for(const id of ['plus','minus','resume']) {
          const button=card.shadowRoot.getElementById(id);
          button.disabled=false;
          button.hidden=false;
          button.removeAttribute('aria-disabled');
          button.click();
        }
        await card._adjust(1);
        await card._adjust(-1);
        await card._comfortAction('resume');
    }""")
    assert page.evaluate("calls") == []
    # Feedback also remains usable when no climate entity is connected.
    page.evaluate("delete hass.states['climate.living']")
    shadow(page)
    for kind in ("too_cold", "too_warm", "comfortable", "too_loud", "draft"):
        page.locator(f'[data-kind="{kind}"]').click()
        assert page.evaluate("calls.at(-1)") == [
            "climatiq",
            "feedback",
            {"entity_id": "sensor.room", "feedback": kind},
        ]
    assert len(page.evaluate("calls")) == 5


def test_shadow_fahrenheit_mobile_and_transition(page):
    page.set_viewport_size({"width": 320, "height": 700})
    page.evaluate(
        "hass.config={unit_system:{temperature:'°F'}}; hass.locale={language:'en'}"
    )
    shadow(page, target=20, step=0.5, preview_reason="hold", preview_c=25)
    page.locator(".summary").click()
    text = page.locator("#automation").inner_text()
    assert "68 °F" in text
    assert "+0.9 °F" in text
    assert not page.locator("#preview").is_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.locator('[data-kind="comfortable"]').focus()
    page.keyboard.press("Space")
    assert len(page.evaluate("calls")) == 1
    shadow(page, state="unexpected", target="<b>unsafe</b>", step=None)
    assert "Unavailable" in page.locator("#automation").inner_text()
    assert "<b>" not in page.locator("#automation").inner_text()
    shadow(page, shadow_control=False)
    automation(page, "paused")
    assert page.locator("#resume").is_visible()
    assert not page.locator("#plus").is_disabled()
    page.locator("#plus").click()
    assert page.evaluate("calls.at(-1)[0]") == "climate"


def system_metrics(page, language="de-DE", metrics=None):
    page.evaluate(
        """({language,metrics}) => {
          hass.locale={language};
          for(const [kind,state] of Object.entries(metrics || {})) {
            const units={power:'W',energy_today:'kWh',energy_yesterday:'kWh',
              degree_days_today:'Kd',degree_days_yesterday:'Kd',
              intensity_today:'kWh/Kd',intensity_yesterday:'kWh/Kd'};
            const id='sensor.renamed_'+kind;
            hass.states[id]={entity_id:id,state,attributes:{climatiq_plant:'abc',
              climatiq_metric:kind,unit_of_measurement:units[kind],reference_c:18.5}};
          }
          const overview=document.createElement('climatiq-system-card');
          overview.setConfig({entity:'sensor.room'});
          overview.hass=hass;
          card.before(overview);
          window.overview=overview;
        }""",
        {"language": language, "metrics": metrics},
    )
    return page.locator("climatiq-system-card")


@pytest.mark.parametrize("language", ["de-DE", "en-US"])
def test_system_metrics_comparison(page, language):
    overview = system_metrics(
        page,
        language,
        {
            "power": "1234.5",
            "energy_today": "6.25",
            "energy_yesterday": "10.75",
            "degree_days_today": "3.5",
            "degree_days_yesterday": "5.5",
            "intensity_today": "1.79",
            "intensity_yesterday": "1.955",
        },
    )
    de = language.startswith("de")
    assert overview.locator("#metrics").is_visible()
    assert overview.locator("#today").inner_text() == ("Heute" if de else "Today")
    assert overview.locator("#yesterday").inner_text() == (
        "Gestern" if de else "Yesterday"
    )
    assert ("bisher" if de else "so far") in overview.locator("#partial").inner_text()
    assert overview.locator("#complete").inner_text() == (
        "ganzer Tag" if de else "full day"
    )
    assert overview.locator("#power").inner_text() == (
        "1.234,5 W" if de else "1,234.5 W"
    )
    assert overview.locator("#energy_today").inner_text() == (
        "6,25 kWh" if de else "6.25 kWh"
    )
    assert ("1,955 kWh/Kd" if de else "1.955 kWh/Kd") in overview.locator(
        "#intensity_yesterday"
    ).inner_text()
    assert ("18,5 °C" if de else "18.5 °C") in overview.locator(
        "#reference"
    ).inner_text()
    assert overview.locator("#degreeRow").is_visible()
    assert ("1 von 1" if de else "1 of 1") in overview.locator("#summary").inner_text()
    page.set_viewport_size({"width": 320, "height": 800})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.evaluate("calls") == []


def test_metrics_do_not_add_rooms_or_cards(page):
    overview = system_metrics(page, metrics={"power": "100", "energy_today": "2"})
    result = page.evaluate("""async () => {
        const strategy=customElements.get('ll-strategy-dashboard-climatiq');
        return await strategy.generate({},hass);
    }""")
    assert len(result["views"]) == 1
    assert len(result["views"][0]["cards"]) == 2
    assert "1 von 1" in overview.locator("#summary").inner_text()
    assert not overview.locator("#degreeRow").is_visible()
    page.evaluate("""() => {
        hass.states['sensor.renamed_power'].attributes.climatiq_plant='other';
        overview.hass={...hass,states:{...hass.states}};
    }""")
    assert not overview.locator("#powerRow").is_visible()
    assert overview.locator("#energy_today").inner_text() == "2 kWh"


def test_no_meters_preserves_system_overview(page):
    overview = system_metrics(page)
    assert not overview.locator("#metrics").is_visible()
    assert overview.locator("#readings").is_visible()
    assert "1 von 1" in overview.locator("#summary").inner_text()
    assert "0,29" in overview.locator("#estimate").inner_text()


@pytest.mark.parametrize(
    "state", ["unknown", "unavailable", "", " ", "NaN", "Infinity", "0x10", "<b>1</b>"]
)
def test_missing_metric_is_not_zero(page, state):
    overview = system_metrics(page, metrics={"energy_today": state})
    assert overview.locator("#energy_today").inner_text() == "—"
    assert overview.locator("#energy_today").get_attribute("title") == "Nicht verfügbar"
    assert overview.locator("#energy_yesterday").inner_text() == "—"
    assert not overview.locator("#intensityRow").is_visible()
    assert not overview.locator("#reference").is_visible()


def test_metric_updates_zero_reference_and_invalid_units(page):
    overview = system_metrics(page, metrics={"power": "0", "intensity_today": "0"})
    assert overview.locator("#power").inner_text() == "0 W"
    assert "0 kWh/Kd" in overview.locator("#intensity_today").inner_text()
    page.evaluate("""() => {
        const state=hass.states['sensor.renamed_intensity_today'];
        hass.states[state.entity_id]={...state,state:'2.25',attributes:{...state.attributes,reference_c:20}};
        overview.hass={...hass,states:{...hass.states}};
    }""")
    assert "2,25 kWh/Kd" in overview.locator("#intensity_today").inner_text()
    assert "20 °C" in overview.locator("#reference").inner_text()
    page.evaluate("""() => {
        hass.states['sensor.renamed_power'].attributes.unit_of_measurement='kW';
        overview.hass={...hass,states:{...hass.states}};
    }""")
    assert overview.locator("#power").inner_text() == "—"
    page.evaluate("""() => {
        delete hass.states['sensor.renamed_power'];
        delete hass.states['sensor.renamed_intensity_today'];
        overview.hass={...hass,states:{...hass.states}};
    }""")
    assert not overview.locator("#metrics").is_visible()


def test_closed_room_card_is_compact(page):
    expect(page.locator("dialog#details")).not_to_be_visible()
    expect(page.locator("#name")).to_be_visible()
    expect(page.locator("#room")).to_be_visible()
    expect(page.locator("#scale")).to_be_visible()
    expect(page.locator("#status")).to_be_visible()
    for selector in ("#feelings", "#controls", "#targetLabel", "#more"):
        expect(page.locator(selector)).not_to_be_visible()
    assert page.evaluate("calls") == []


@pytest.mark.parametrize("width", [280, 320, 420])
@pytest.mark.parametrize("language", ["de", "en"])
def test_room_tile_icon_two_lines_and_narrow_layout(page, width, language):
    page.set_viewport_size({"width": width, "height": 800})
    page.evaluate(
        """language => {
      hass.locale={language};
      hass.states['climate.living'].attributes.friendly_name='Living room · South-facing windows';
      card.hass={...hass,states:{...hass.states}};
    }""",
        language,
    )
    expect(page.locator(".climate-icon svg")).to_be_visible()
    expect(page.locator(".open-indicator")).to_be_visible()
    expect(page.locator("#scale")).to_be_visible()
    assert page.locator(".summary").get_attribute("aria-haspopup") == "dialog"
    assert (
        page.locator("#name").get_attribute("title")
        == "Living room · South-facing windows"
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.locator(".summary").evaluate(
        "node => node.scrollWidth <= node.clientWidth"
    )
    icon, name, room, status, band, bar = [
        page.locator(selector).bounding_box()
        for selector in (
            ".climate-icon",
            "#name",
            "#room",
            "#status",
            "#band",
            "#scale",
        )
    ]
    assert icon["x"] < name["x"] < room["x"]
    assert status["y"] > name["y"]
    assert band["y"] > room["y"]
    assert bar["y"] > status["y"]
    assert page.locator(".summary").bounding_box()["height"] < 120
    page.locator(".summary").click()
    expect(page.locator("dialog#details")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator(".summary")).to_be_focused()
    assert page.evaluate("calls") == []


@pytest.mark.parametrize(
    "state", ["within", "below", "above", "unknown", "unavailable"]
)
def test_room_tile_icon_follows_state_and_ha_theme(page, state):
    page.evaluate(
        """state => {
      document.body.style.setProperty('--success-color','#148b68');
      document.body.style.setProperty('--info-color','#216ec4');
      document.body.style.setProperty('--warning-color','#c66b16');
      const sensor=hass.states['sensor.room'];
      hass.states['sensor.room']={...sensor,state};
      card.hass={...hass,states:{...hass.states}};
    }""",
        state,
    )
    expected = {
        "within": "rgb(20, 139, 104)",
        "below": "rgb(33, 110, 196)",
        "above": "rgb(198, 107, 22)",
        "unknown": "rgb(82, 96, 107)",
        "unavailable": "rgb(82, 96, 107)",
    }[state]
    assert (
        page.locator(".climate-icon").evaluate("node=>getComputedStyle(node).color")
        == expected
    )
    assert page.locator(".summary").get_attribute("data-state") == state
    assert page.evaluate("calls") == []


@pytest.mark.parametrize("language", ["de", "en"])
@pytest.mark.parametrize("method", ["close", "escape", "backdrop"])
def test_room_dialog_close_and_focus_return(page, language, method):
    page.set_viewport_size({"width": 640, "height": 900})
    page.evaluate("language => {hass.locale={language};card.hass={...hass}}", language)
    summary = page.locator(".summary")
    dialog = page.locator("dialog#details")
    summary.click()
    expect(dialog).to_be_visible()
    assert dialog.evaluate("node => node.matches(':modal')")
    assert dialog.evaluate("node => node.contains(node.getRootNode().activeElement)")
    expect(page.locator("#close")).to_have_accessible_name(re.compile(".+"))
    assert page.evaluate("calls") == []
    if method == "close":
        page.locator("#close").click()
    elif method == "escape":
        page.keyboard.press("Escape")
    else:
        box = dialog.bounding_box()
        assert box is not None
        corners = [(1, 1), (638, 1), (1, 898), (638, 898)]
        outside = next(
            (
                (x, y)
                for x, y in corners
                if not (
                    box["x"] <= x <= box["x"] + box["width"]
                    and box["y"] <= y <= box["y"] + box["height"]
                )
            ),
            None,
        )
        assert outside is not None, "Dialog needs space for backdrop dismissal"
        page.mouse.click(*outside)
    expect(dialog).not_to_be_visible()
    expect(summary).to_be_focused()
    assert not dialog.evaluate("node => node.open")
    assert page.evaluate("calls") == []
    summary.click()
    expect(dialog).to_be_visible()
    page.locator("#close").click()
    expect(summary).to_be_focused()


@pytest.mark.parametrize("key", ["Enter", "Space"])
def test_room_dialog_keyboard_focus_containment(page, key):
    summary = page.locator(".summary")
    summary.focus()
    page.keyboard.press(key)
    dialog = page.locator("dialog#details")
    expect(dialog).to_be_visible()
    # Both tab directions must stay inside the modal, including wraparound.
    for direction in ("Tab", "Shift+Tab"):
        for _ in range(16):
            page.keyboard.press(direction)
            assert dialog.evaluate(
                "node => node.contains(node.getRootNode().activeElement)"
            )
    page.keyboard.press("Escape")
    expect(summary).to_be_focused()
    assert page.evaluate("calls") == []


def test_room_dialog_survives_hass_updates_and_inside_clicks(page):
    page.locator(".summary").click()
    dialog = page.locator("dialog#details")
    page.locator('[data-kind="comfortable"]').focus()
    page.evaluate("update('heat',{temperature:23.5})")
    page.evaluate("""() => {
        const sensor=hass.states['sensor.room'];
        hass.states['sensor.room']={...sensor,attributes:{...sensor.attributes,room_c:22.7}};
        card.hass={...hass,states:{...hass.states}};
    }""")
    expect(dialog).to_be_visible()
    assert dialog.evaluate("node => node.matches(':modal')")
    expect(page.locator('[data-kind="comfortable"]')).to_be_focused()
    expect(page.locator("#room")).to_contain_text("22,7 °C")
    expect(page.locator("#target")).to_contain_text("23,5 °C")
    assert page.evaluate("calls") == []
    page.locator("#targetLabel").click()
    expect(dialog).to_be_visible()
    page.locator('[data-kind="comfortable"]').click()
    expect(dialog).to_be_visible()
    assert page.evaluate("calls") == [
        [
            "climatiq",
            "feedback",
            {"entity_id": "sensor.room", "feedback": "comfortable"},
        ]
    ]


def test_room_dialog_instances_are_independent(page):
    page.evaluate("""() => {
        const original=hass.states['sensor.room'];
        hass.states['sensor.bed']={...original,entity_id:'sensor.bed',attributes:{
          ...original.attributes,climate_entity:'climate.bed',system_name:'Bedroom'}};
        hass.states['climate.bed']={state:'heat',attributes:{
          ...hass.states['climate.living'].attributes,friendly_name:'Bedroom'}};
        window.bed=document.createElement('climatiq-card');
        bed.setConfig({entity:'sensor.bed'});
        bed.hass={...hass,states:{...hass.states}};
        card.after(bed);
    }""")
    first, second = page.locator("climatiq-card").all()
    first.locator(".summary").click()
    expect(first.locator("dialog#details")).to_be_visible()
    expect(second.locator("dialog#details")).not_to_be_visible()
    first.locator("#close").click()
    expect(first.locator(".summary")).to_be_focused()
    second.locator(".summary").click()
    expect(first.locator("dialog#details")).not_to_be_visible()
    expect(second.locator("dialog#details")).to_be_visible()
    assert page.evaluate("calls") == []
    second.locator('[data-kind="too_warm"]').click()
    assert page.evaluate("calls") == [
        ["climatiq", "feedback", {"entity_id": "sensor.bed", "feedback": "too_warm"}]
    ]
    page.keyboard.press("Escape")
    expect(second.locator(".summary")).to_be_focused()
    expect(first.locator("dialog#details")).not_to_be_visible()


def create_config_editor(page, kind, config=None, multiple_rooms=False):
    """Use each card's public editor factory, with listeners before rendering."""
    config = config or {
        "type": f"custom:{kind}",
        "entity": "sensor.room",
        "foreign_option": {"keep": [1, "unchanged"]},
    }
    page.evaluate(
        """async ({kind,config,multiple}) => {
          const room=hass.states['sensor.room'];
          if(multiple) hass.states['sensor.second_room']={...room,
            entity_id:'sensor.second_room',attributes:{...room.attributes,
              climate_entity:'climate.second_room',friendly_name:'Second room'}};
          hass.states['sensor.other_plant']={...room,entity_id:'sensor.other_plant',
            attributes:{...room.attributes,climatiq_system:'xyz',
              system_name:'Other plant',climate_entity:'climate.other'}};
          hass.states['sensor.unrelated']={entity_id:'sensor.unrelated',state:'21',
            attributes:{friendly_name:'Not ClimatIQ',unit_of_measurement:'°C'}};
          hass.states['sensor.plant_power']={entity_id:'sensor.plant_power',state:'500',
            attributes:{climatiq_plant:'abc',climatiq_metric:'power',unit_of_measurement:'W'}};
          window.editorEvents=[];
          window.bubbledEditorEvents=[];
          window.editorInput=JSON.parse(JSON.stringify(config));
          window.editorOriginal=JSON.parse(JSON.stringify(config));
          const Card=customElements.get(kind);
          window.editor=await Card.getConfigElement();
          editor.id='test-config-editor';
          const host=document.createElement('div');
          host.id='test-editor-container';
          host.addEventListener('config-changed',event=>{
            bubbledEditorEvents.push(JSON.parse(JSON.stringify(event.detail.config)));
          });
          editor.addEventListener('config-changed',event=>{
            editorEvents.push({config:JSON.parse(JSON.stringify(event.detail.config)),
              bubbles:event.bubbles,composed:event.composed});
          });
          host.append(editor);
          document.body.append(host);
          editor.setConfig(editorInput);
          editor.hass={...hass,states:{...hass.states}};
        }""",
        {"kind": kind, "config": config, "multiple": multiple_rooms},
    )
    return page.locator("#test-config-editor")


@pytest.mark.parametrize("kind", ["climatiq-card", "climatiq-system-card"])
def test_config_editor_defaults_and_silent_render(page, kind):
    editor = create_config_editor(page, kind)
    expect(editor.locator("select#entity")).to_have_value("sensor.room")
    assert editor.locator("#language").count() == 0
    expect(editor.locator("input#show_defrost")).to_be_visible()
    expect(editor.locator("input#show_defrost")).to_be_checked()
    if kind == "climatiq-system-card":
        expect(editor.locator("input#show_metrics")).to_be_checked()
    else:
        assert not editor.locator("#show_metrics").is_visible()
    page.evaluate("""() => {
        editor.setConfig({...editorOriginal});
        editor.hass={...hass,language:'en',locale:{language:'en'},states:{...hass.states}};
    }""")
    assert page.evaluate("editorEvents") == []
    assert page.evaluate("bubbledEditorEvents") == []
    assert page.evaluate("calls") == []
    assert page.evaluate("JSON.stringify(editorInput)===JSON.stringify(editorOriginal)")


def test_room_editor_lists_only_comfort_entities_and_hides_shared_defrost(page):
    editor = create_config_editor(page, "climatiq-card", multiple_rooms=True)
    values = editor.locator("select#entity option").evaluate_all(
        "options => options.map(option=>option.value).filter(Boolean)"
    )
    assert set(values) == {"sensor.room", "sensor.second_room", "sensor.other_plant"}
    assert len(values) == 3
    assert not editor.locator("#show_defrost").is_visible()
    assert page.evaluate("editorEvents") == []
    assert page.evaluate("calls") == []


def test_system_editor_groups_plants_and_keeps_selected_room(page):
    editor = create_config_editor(
        page,
        "climatiq-system-card",
        {"type": "custom:climatiq-system-card", "entity": "sensor.second_room"},
        multiple_rooms=True,
    )
    values = editor.locator("select#entity option").evaluate_all(
        "options => options.map(option=>option.value).filter(Boolean)"
    )
    assert set(values) == {"sensor.second_room", "sensor.other_plant"}
    assert len(values) == 2
    expect(editor.locator("select#entity")).to_have_value("sensor.second_room")
    expect(editor.locator("input#show_defrost")).to_be_visible()
    expect(editor.locator("input#show_metrics")).to_be_visible()
    page.evaluate("editor.hass={...hass,states:{...hass.states}}")
    expect(editor.locator("select#entity")).to_have_value("sensor.second_room")
    assert page.evaluate("editorEvents") == []


@pytest.mark.parametrize("kind", ["climatiq-card", "climatiq-system-card"])
def test_config_editor_preserves_missing_saved_entity(page, kind):
    editor = create_config_editor(
        page, kind, {"type": f"custom:{kind}", "entity": "sensor.removed_room"}
    )
    expect(editor.locator("select#entity")).to_have_value("sensor.removed_room")
    option = editor.locator('select#entity option[value="sensor.removed_room"]')
    assert option.count() == 1
    assert option.inner_text().strip()
    page.evaluate("editor.hass={...hass,states:{...hass.states}}")
    expect(editor.locator("select#entity")).to_have_value("sensor.removed_room")
    assert page.evaluate("editorEvents") == []
    assert page.evaluate("calls") == []


@pytest.mark.parametrize("kind", ["climatiq-card", "climatiq-system-card"])
def test_config_editor_changes_emit_complete_preserved_config(page, kind):
    editor = create_config_editor(page, kind)
    editor.locator("select#entity").select_option("sensor.other_plant")
    events = page.evaluate("editorEvents")
    assert len(events) == 1
    assert events[0]["bubbles"] is True
    assert events[0]["composed"] is True
    expected = {
        **page.evaluate("editorOriginal"),
        "entity": "sensor.other_plant",
    }
    assert events[0]["config"] == expected
    assert page.evaluate("bubbledEditorEvents") == [expected]
    editor.locator("input#show_defrost").uncheck()
    expected["show_defrost"] = False
    assert page.evaluate("editorEvents.at(-1).config") == expected
    editor.locator("input#show_defrost").check()
    expected["show_defrost"] = True
    assert page.evaluate("editorEvents.at(-1).config") == expected
    count = 3
    if kind == "climatiq-system-card":
        editor.locator("input#show_metrics").uncheck()
        expected["show_metrics"] = False
        assert page.evaluate("editorEvents.at(-1).config") == expected
        editor.locator("input#show_metrics").check()
        expected["show_metrics"] = True
        count += 2
    assert page.evaluate("editorEvents.at(-1).config") == expected
    assert len(page.evaluate("editorEvents")) == count
    assert len(page.evaluate("bubbledEditorEvents")) == count
    assert all(
        event["bubbles"] and event["composed"]
        for event in page.evaluate("editorEvents")
    )
    assert page.evaluate("JSON.stringify(editorInput)===JSON.stringify(editorOriginal)")
    assert page.evaluate("calls") == []


@pytest.mark.parametrize("kind", ["climatiq-card", "climatiq-system-card"])
def test_config_editor_explicit_false_survives_rerender(page, kind):
    config = {
        "type": f"custom:{kind}",
        "entity": "sensor.room",
        "show_defrost": False,
        "show_metrics": False,
        "foreign_option": "keep",
    }
    editor = create_config_editor(page, kind, config)
    expect(editor.locator("input#show_defrost")).not_to_be_checked()
    if kind == "climatiq-system-card":
        expect(editor.locator("input#show_metrics")).not_to_be_checked()
    page.evaluate("editor.hass={...hass,states:{...hass.states}}")
    expect(editor.locator("input#show_defrost")).not_to_be_checked()
    assert page.evaluate("editorEvents") == []
    editor.locator("select#entity").select_option("sensor.other_plant")
    assert page.evaluate("editorEvents.at(-1).config") == {
        **config,
        "entity": "sensor.other_plant",
    }
    assert page.evaluate("calls") == []


def test_learning_confirmation_and_retraction_are_room_scoped(page):
    page.evaluate("""() => {
        const room=hass.states["sensor.room"];
        hass.states["sensor.room"]={...room,attributes:{...room.attributes,
            shadow_control:true,comfort_feedback_last_id:"first",
            comfort_learning:{status:"suggested",days:4,local_hours:"18:00–21:00",suggested_target_c:22.5},
            thermal_forecast_30_c:21.9,thermal_forecast_60_c:20.0,
            thermal_quality:{"30":{selected_model:"optional"},"60":{selected_model:"persistence"}}}};
        card.hass={...hass,states:{...hass.states}};
    }""")
    page.locator(".summary").click()
    page.locator("#learningLabel").click()
    expect(page.locator("#learning")).to_contain_text("22,5 °C")
    expect(page.locator("#thermal")).to_have_text("30 min · 21,9 °C")
    assert page.evaluate("calls") == []
    page.locator("#discard").click()
    assert page.evaluate("calls") == [
        [
            "climatiq",
            "discard_feedback",
            {"entity_id": "sensor.room", "record_id": "first"},
        ]
    ]
    page.locator("[data-kind=too_warm]").click()
    assert page.evaluate("calls.at(-1)") == [
        "climatiq",
        "feedback",
        {"entity_id": "sensor.room", "feedback": "too_warm", "confirmed": True},
    ]
    assert page.locator("#plus").is_disabled()


@pytest.mark.parametrize("language", ["de", "en"])
def test_native_cold_feedback_requests_heat_only_from_direct_active_vote(
    page, language
):
    page.evaluate(
        """language => {
          hass.locale={language};
          window.comfortState=(state, attributes={}) => {
            const room=hass.states["sensor.room"];
            hass.states["sensor.room"]={...room,attributes:{...room.attributes,
              native_control:true,automation_state:state,comfort_feedback_last_id:"first",
              comfort_learning:{mode:"active",status:"suggested",days:4,local_hours:"18:00–21:00",
                suggested_target_c:22.25,effective_min_c:21.5,effective_max_c:23,review_limit:"upper",
                min_limit_c:20,max_limit_c:21.5,shift_c:1.5},...attributes}};
            card.hass={...hass,states:{...hass.states}};
          };
          comfortState("active");
        }""",
        language,
    )
    page.locator(".summary").click()
    expect(page.locator("#feedbackNote")).to_contain_text(
        "das Heizen starten" if language == "de" else "start heating"
    )
    page.locator("#learningLabel").click()
    expect(page.locator("#learning")).to_contain_text(
        "Bevorzugter Bereich 21,5 °C – 23 °C · Startbereich 20 °C – 21,5 °C"
        if language == "de"
        else "Preferred range 21.5 °C – 23 °C · Initial range 20 °C – 21.5 °C"
    )
    page.locator("[data-kind=too_cold]").click()
    expect(page.locator("#learning")).to_contain_text(
        "Obergrenze prüfen" if language == "de" else "Review that limit"
    )
    vote = {"entity_id": "sensor.room", "feedback": "too_cold", "confirmed": True}
    assert page.evaluate("calls") == [
        ["climatiq", "feedback", {**vote, "request_heat": True}]
    ]
    page.evaluate("comfortState('active',{heat_request:'pending'})")
    expect(page.locator("#automation")).to_contain_text(
        "Heizanfrage wartet" if language == "de" else "Heating request awaiting"
    )
    page.locator("#plus").click()
    page.locator("#confirmReason").click()
    assert page.evaluate("calls.at(-1)") == ["climatiq", "feedback", vote]
    page.locator("#discard").click()
    expect(page.locator("#feedback")).to_contain_text(
        "Gerätebefehle bleiben wirksam"
        if language == "de"
        else "commands already issued remain"
    )
    for state, attributes in [
        ("paused", {}),
        ("holding", {}),
        ("active", {"shadow_control": True}),
        ("active", {"native_control": False, "shadow_control": False}),
    ]:
        page.evaluate(
            "args => comfortState(...args)",
            [state, {**attributes, "heat_request": None}],
        )
        expect(page.locator("#feedbackNote")).to_contain_text(
            "zur Beobachtung" if language == "de" else "for observation"
        )
        page.locator("[data-kind=too_cold]").click()
        assert page.evaluate("calls.at(-1)") == ["climatiq", "feedback", vote]


def plant_activity(page, attributes=None, state="running", plant="abc"):
    page.evaluate(
        """({attributes,state,plant}) => {
          hass.states['sensor.renamed_activity']={entity_id:'sensor.renamed_activity',state,
            attributes:{climatiq_plant:plant,climatiq_metric:'plant_activity',...attributes}};
          overview.hass={...hass,states:{...hass.states}};
        }""",
        {"attributes": attributes or {}, "state": state, "plant": plant},
    )


@pytest.mark.parametrize("language", ["de-DE", "en-US"])
@pytest.mark.parametrize(
    "source,de_source,en_source",
    [
        ("sensor", "gemessen", "measured"),
        ("frequency", "aus Frequenz abgeleitet", "inferred from frequency"),
        ("power", "aus Leistung abgeleitet", "inferred from power"),
    ],
)
def test_plant_activity_sources_and_projected_number(
    page, language, source, de_source, en_source
):
    overview = system_metrics(page, language)
    plant_activity(
        page,
        {
            "compressor_state": "running",
            "compressor_source": source,
            "defrost_state": "possible",
            "defrost_source": "power",
            "expected_defrost_next_hour": 0.29,
            "observed_minutes": 45,
            "duty_fraction": 0.4,
            "estimated_starts": 3,
            "estimated_short_cycles": 1,
            "humidity_known": False,
        },
    )
    de = language.startswith("de")
    expect(overview.locator("#activity")).to_be_visible()
    expect(overview.locator("#estimate")).not_to_be_visible()
    expect(overview.locator("#compressor")).to_contain_text(
        "Läuft" if de else "Running"
    )
    expect(overview.locator("#compressor")).to_contain_text(
        de_source if de else en_source
    )
    expect(overview.locator("#defrostState")).to_contain_text(
        "Möglich" if de else "Possible"
    )
    expect(overview.locator("#defrostProjection")).to_contain_text(
        "0,29" if de else "0.29"
    )
    assert "%" not in overview.locator("#defrostProjection").inner_text()
    expect(overview.locator("#activityStats")).not_to_be_visible()
    overview.locator("#activityMore").click()
    expect(overview.locator("#activityCaveat")).to_contain_text(
        "unveränderten Bedingungen" if de else "unchanged conditions"
    )
    expect(overview.locator("#activityHumidity")).to_contain_text(
        "gesättigte Luft" if de else "saturated air"
    )
    expect(overview.locator("#activityStats")).to_contain_text("40 %")
    assert ("Kurzzyklen: 1" if de else "short cycles: 1") in overview.locator(
        "#activityStats"
    ).inner_text()
    page.set_viewport_size({"width": 320, "height": 800})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.evaluate("calls") == []


@pytest.mark.parametrize("language", ["de", "en"])
@pytest.mark.parametrize(
    "compressor,defrost",
    [("running", "active"), ("idle", "inactive"), ("uncertain", "uncertain")],
)
def test_plant_activity_measured_states_and_unknown_counts(
    page, language, compressor, defrost
):
    overview = system_metrics(page, language)
    plant_activity(
        page,
        {
            "compressor_state": compressor,
            "compressor_source": "sensor",
            "defrost_state": defrost,
            "defrost_source": "sensor",
            "expected_defrost_next_hour": None,
            "observed_minutes": 2.5,
            "duty_fraction": None,
            "estimated_starts": None,
            "estimated_short_cycles": None,
            "humidity_known": True,
        },
    )
    de = language == "de"
    states = {
        "running": ("Läuft", "Running"),
        "idle": ("Ruht", "Idle"),
        "uncertain": ("Unklar", "Uncertain"),
        "active": ("Aktiv", "Active"),
        "inactive": ("Inaktiv", "Inactive"),
    }
    expect(overview.locator("#compressor")).to_contain_text(
        states[compressor][0 if de else 1]
    )
    expect(overview.locator("#defrostState")).to_contain_text(
        states[defrost][0 if de else 1]
    )
    expect(overview.locator("#defrostProjection")).to_contain_text("—")
    overview.locator("#activityMore").click()
    expect(overview.locator("#activityStats")).to_contain_text(
        "Kurzzyklen: —" if de else "short cycles: —"
    )
    expect(overview.locator("#activityHumidity")).not_to_be_visible()


@pytest.mark.parametrize("state", ["unknown", "unavailable"])
def test_unavailable_plant_activity_suppresses_stale_data_and_rate_fallback(
    page, state
):
    overview = system_metrics(page)
    data = {
        "compressor_state": "running",
        "compressor_source": "sensor",
        "defrost_state": "active",
        "defrost_source": "sensor",
        "expected_defrost_next_hour": 2.75,
        "humidity_known": False,
    }
    plant_activity(page, data)
    expect(overview.locator("#defrostProjection")).to_contain_text("2,75")
    plant_activity(page, data, state=state)
    expect(overview.locator("#compressor")).to_contain_text("Unklar")
    expect(overview.locator("#defrostState")).to_contain_text("Unklar")
    expect(overview.locator("#defrostProjection")).to_contain_text(
        "Anlagendaten nicht verfügbar"
    )
    expect(overview.locator("#estimate")).not_to_be_visible()
    expect(overview.locator("#activityStats")).not_to_be_visible()
    expect(overview.locator("#activityHumidity")).not_to_be_visible()
    assert "2,75" not in overview.locator("#activity").inner_text()


def test_plant_activity_toggle_mapping_and_legacy_fallback(page):
    overview = system_metrics(page)
    expect(overview.locator("#estimate")).to_be_visible()
    plant_activity(page, {"expected_defrost_next_hour": 0}, plant="other")
    expect(overview.locator("#activity")).not_to_be_visible()
    expect(overview.locator("#estimate")).to_be_visible()
    plant_activity(page, {"expected_defrost_next_hour": 0, "humidity_known": True})
    expect(overview.locator("#defrostProjection")).to_contain_text(": 0")
    page.evaluate("overview.setConfig({entity:'sensor.room',show_defrost:false})")
    expect(overview.locator("#activity")).not_to_be_visible()
    expect(overview.locator("#estimate")).not_to_be_visible()
    page.evaluate(
        "overview.setConfig({entity:'sensor.room',show_defrost:true,show_metrics:false})"
    )
    expect(overview.locator("#activity")).to_be_visible()
    page.evaluate(
        "delete hass.states['sensor.renamed_activity']; overview.hass={...hass,states:{...hass.states}}"
    )
    expect(overview.locator("#activity")).not_to_be_visible()
    expect(overview.locator("#estimate")).to_be_visible()


def test_plant_activity_does_not_add_rooms_cards_or_room_content(page):
    overview = system_metrics(page)
    plant_activity(page, {"expected_defrost_next_hour": 1})
    expect(overview.locator("#summary")).to_contain_text("1 von 1")
    config = page.evaluate(
        "customElements.get('ll-strategy-dashboard-climatiq').generate({},hass)"
    )
    assert len(config["views"]) == 1
    assert len(config["views"][0]["cards"]) == 2
    assert page.locator("climatiq-card #activity").count() == 0
    assert page.evaluate("calls") == []


@pytest.mark.parametrize("value", [-1, "0.5", None])
def test_plant_activity_rejects_invalid_projection_values(page, value):
    overview = system_metrics(page)
    plant_activity(
        page,
        {
            "expected_defrost_next_hour": value,
            "estimated_starts": -1,
            "estimated_short_cycles": None,
            "duty_fraction": 2,
            "compressor_state": "<b>running</b>",
            "compressor_source": "bogus",
        },
    )
    expect(overview.locator("#defrostProjection")).to_contain_text("—")
    expect(overview.locator("#compressor")).to_have_text("Unklar · Quelle unbekannt")
    overview.locator("#activityMore").click()
    expect(overview.locator("#activityStats")).to_contain_text("Starts: —")


def test_retired_controller_pause_cannot_trigger_resume(page):
    automation(page, "paused")
    page.evaluate("""() => {
        const sensor=hass.states['sensor.room'];
        hass.states['sensor.room']={...sensor,attributes:{...sensor.attributes,native_control:false}};
        card.hass={...hass,states:{...hass.states}};
    }""")
    page.locator(".summary").click()
    expect(page.locator("#automation")).to_contain_text("Nicht verbunden")
    expect(page.locator("#resume")).not_to_be_visible()
    page.evaluate("""async () => {
        const button=card.shadowRoot.getElementById('resume');
        button.hidden=false;
        button.removeAttribute('aria-disabled');
        button.click();
        await card._comfortAction('resume');
    }""")
    assert page.evaluate("calls") == []


@pytest.mark.parametrize("native", [False, True])
def test_retired_controller_veto_blocks_card_writes_until_confirmed(page, native):
    page.evaluate(
        """native => {
        const sensor=hass.states['sensor.room'];
        hass.states['sensor.room']={...sensor,attributes:{...sensor.attributes,
          native_control:native,control_requires_confirmation:true,automation_state:'paused',
          pause_until:'2026-12-15T18:30:00+01:00'}};
        card.hass={...hass,states:{...hass.states}};
    }""",
        native,
    )
    page.locator(".summary").click()
    expect(page.locator("#plus")).to_be_disabled()
    expect(page.locator("#minus")).to_be_disabled()
    expect(page.locator("#resume")).not_to_be_visible()
    expect(page.locator("#blocked")).to_contain_text("Neukonfigurieren")
    page.evaluate("""async () => {
        for(const id of ['plus','minus','resume']) {
          const button=card.shadowRoot.getElementById(id);
          button.hidden=false;button.disabled=false;button.removeAttribute('aria-disabled');button.click();
        }
        await card._adjust(1);await card._adjust(-1);await card._comfortAction('resume');
    }""")
    assert page.evaluate("calls") == []
    page.locator("[data-kind=comfortable]").click()
    assert page.evaluate("calls") == [
        [
            "climatiq",
            "feedback",
            {"entity_id": "sensor.room", "feedback": "comfortable"},
        ]
    ]


def energy_flow_card(page, *, second_room=False, config=None):
    """Use the existing synthetic HA fixture; never a live instance or service."""
    page.evaluate(
        """({second,config}) => {
          if(!customElements.get('climatiq-flow-card'))
            throw new Error('ClimatIQ energy flow card implementation is not loaded');
          const room=hass.states['sensor.room'];
          const climate=hass.states['climate.living'];
          hass.states['climate.living']={...climate,
            attributes:{...climate.attributes,hvac_action:'heating'}};
          if(second){
            hass.states['sensor.bed']={...room,entity_id:'sensor.bed',attributes:{
              ...room.attributes,climate_entity:'climate.bed',room_c:21.8}};
            hass.states['climate.bed']={...climate,state:'heat',attributes:{
              ...climate.attributes,friendly_name:'Bedroom',hvac_action:'idle'}};
          }
          hass.states['sensor.flow_power']={entity_id:'sensor.flow_power',state:'700',
            attributes:{climatiq_plant:'abc',climatiq_metric:'power',unit_of_measurement:'W'}};
          window.flow=document.createElement('climatiq-flow-card');
          flow.id='energy-flow-under-test';
          flow.setConfig({entity:'sensor.room',...config});
          flow.hass={...hass,states:{...hass.states}};
          card.after(flow);
        }""",
        {"second": second_room, "config": config or {}},
    )
    return page.locator("#energy-flow-under-test")


def update_energy_flow(page, mode, action):
    page.evaluate(
        """({mode,action}) => {
          const climate=hass.states['climate.living'];
          const attributes={...climate.attributes};
          if(action===null) delete attributes.hvac_action;
          else attributes.hvac_action=action;
          hass.states['climate.living']={...climate,state:mode,attributes};
          flow.hass={...hass,states:{...hass.states}};
        }""",
        {"mode": mode, "action": action},
    )


@pytest.mark.parametrize(
    ("mode", "action", "moving"),
    [
        ("heat", "heating", True),
        ("cool", "cooling", True),
        ("heat", None, False),
        ("cool", None, False),
        ("heat", "idle", False),
        ("heat", "off", False),
        ("off", "heating", False),
        ("unavailable", "heating", False),
        ("unknown", "cooling", False),
        ("heat", "cooling", False),
        ("cool", "heating", False),
    ],
)
def test_energy_flow_requires_matching_real_hvac_action(page, mode, action, moving):
    flow = energy_flow_card(page)
    update_energy_flow(page, mode, action)
    indoor = flow.locator('button.indoor[data-entity="sensor.room"]')
    expect(indoor).to_be_visible()
    assert indoor.get_attribute("data-action")
    if moving:
        expect(indoor).to_have_attribute("data-action", action)
        assert flow.locator(".moving").count() > 0
    else:
        assert flow.locator(".moving").count() == 0
    assert page.evaluate("calls") == []


def test_energy_flow_updates_animation_without_replacing_focused_room(page):
    flow = energy_flow_card(page)
    indoor = flow.locator('button.indoor[data-entity="sensor.room"]')
    indoor.focus()
    for mode, action in (("heat", "idle"), ("cool", "cooling"), ("off", "off")):
        update_energy_flow(page, mode, action)
        expect(indoor).to_be_focused()
        assert bool(flow.locator(".moving").count()) == (action == "cooling")
    expect(indoor).to_have_attribute("data-action", "off")
    assert page.evaluate("calls") == []


def test_energy_flow_animate_option_and_reduced_motion(page):
    flow = energy_flow_card(page)
    assert flow.locator(".moving").count() > 0  # animate defaults to true.
    page.evaluate("flow.setConfig({entity:'sensor.room',animate:false})")
    assert flow.locator(".moving").count() == 0
    page.evaluate("flow.setConfig({entity:'sensor.room',animate:true})")
    assert flow.locator(".moving").count() > 0
    page.emulate_media(reduced_motion="reduce")
    assert flow.locator(".moving").evaluate_all(
        "nodes => nodes.every(node=>getComputedStyle(node).animationName==='none' || "
        "getComputedStyle(node).animationDuration==='0s')"
    )
    assert page.evaluate("calls") == []


def test_energy_flow_outdoor_opens_system_dialog_and_restores_focus(page):
    flow = energy_flow_card(page, config={"show_metrics": False})
    outdoor = flow.locator("button#outdoor")
    outdoor.focus()
    page.keyboard.press("Enter")
    dialog = flow.locator("dialog#plantDetails")
    expect(dialog).to_be_visible()
    assert dialog.evaluate("node=>node.matches(':modal')")
    expect(dialog.locator("climatiq-system-card")).to_be_visible()
    expect(dialog.locator("climatiq-system-card #metrics")).not_to_be_visible()
    expect(dialog.locator("button#closePlant")).to_be_focused()
    for key in ("Tab", "Shift+Tab"):
        for _ in range(5):
            page.keyboard.press(key)
            assert dialog.evaluate(
                # Chromium permits the browser-chrome Tab stop (BODY) in native
                # dialogs. No control in the inert page may receive focus.
                "node=>node.matches(':modal') && ("
                "node.contains(node.getRootNode().activeElement) || "
                "document.activeElement===document.body)"
            )
            expect(outdoor).not_to_be_focused()
    page.keyboard.press("Escape")
    expect(dialog).not_to_be_visible()
    expect(outdoor).to_be_focused()
    assert page.evaluate("calls") == []


def test_energy_flow_room_dialog_preserves_shadow_lock_and_updates(page):
    flow = energy_flow_card(page, second_room=True)
    page.evaluate("""() => {
      const room=hass.states['sensor.bed'];
      hass.states['sensor.bed']={...room,attributes:{...room.attributes,
        shadow_control:true,shadow_state:'hold',shadow_setpoint_c:22,
        automation_state:'paused',pause_until:'2099-01-01T10:00:00+00:00'}};
      flow.hass={...hass,states:{...hass.states}};
    }""")
    indoor = flow.locator('button.indoor[data-entity="sensor.bed"]')
    indoor.focus()
    page.keyboard.press("Space")
    dialog = flow.locator("climatiq-card dialog#details[open]")
    expect(dialog).to_be_visible()
    expect(dialog.locator("#roomTitle")).to_have_text("Bedroom")
    expect(dialog.locator("#plus")).to_be_disabled()
    expect(dialog.locator("#minus")).to_be_disabled()
    expect(dialog.locator("#resume")).not_to_be_visible()
    page.evaluate("""() => {
      const room=hass.states['sensor.bed'];
      hass.states['sensor.bed']={...room,attributes:{...room.attributes,room_c:22.6}};
      flow.hass={...hass,states:{...hass.states}};
    }""")
    expect(dialog).to_be_visible()
    expect(dialog.locator("#comfort")).to_contain_text("22,6 °C")
    page.keyboard.press("Escape")
    expect(dialog).not_to_be_visible()
    expect(indoor).to_be_focused()
    assert page.evaluate("calls") == []


def test_energy_flow_systems_and_room_power_are_not_mixed(page):
    flow = energy_flow_card(page, second_room=True)
    page.evaluate("""() => {
      const room=hass.states['sensor.room'];
      hass.states['sensor.other_flow']={...room,entity_id:'sensor.other_flow',attributes:{
        ...room.attributes,climatiq_system:'other',climate_entity:'climate.other_flow',
        system_name:'Other system'}};
      hass.states['climate.other_flow']={state:'cool',attributes:{
        friendly_name:'Other room',temperature:24,hvac_action:'cooling',
        min_temp:16,max_temp:30,target_temp_step:0.5,supported_features:1}};
      window.otherFlow=document.createElement('climatiq-flow-card');
      otherFlow.id='second-energy-flow';
      otherFlow.setConfig({entity:'sensor.other_flow'});
      otherFlow.hass={...hass,states:{...hass.states}};
      flow.after(otherFlow);
      flow.hass={...hass,states:{...hass.states}};
    }""")
    other = page.locator("#second-energy-flow")
    assert flow.locator("button.indoor").count() == 2
    assert other.locator("button.indoor").count() == 1
    assert flow.locator('[data-entity="sensor.other_flow"]').count() == 0
    assert other.locator('[data-entity="sensor.room"]').count() == 0
    for room in flow.locator("button.indoor").all():
        assert not re.search(r"\d\s*(?:kW|W)\b", room.inner_text())
    flow.locator('button.indoor[data-entity="sensor.bed"]').click()
    expect(flow.locator("climatiq-card dialog#details[open]")).to_be_visible()
    assert other.locator("dialog[open]").count() == 0
    page.keyboard.press("Escape")
    assert page.evaluate("calls") == []


@pytest.mark.parametrize("language", ["de", "en"])
def test_energy_flow_narrow_layout_long_names_and_dialog(page, language):
    page.set_viewport_size({"width": 280, "height": 700})
    flow = energy_flow_card(page, second_room=True)
    page.evaluate(
        """language => {
      hass.locale={language};
      const state=hass.states['climate.living'];
      hass.states['climate.living']={...state,attributes:{...state.attributes,
        friendly_name:'Living room with very long descriptive name'}};
      flow.hass={...hass,states:{...hass.states}};
    }""",
        language,
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert flow.evaluate("node=>node.scrollWidth<=node.clientWidth")
    for button in flow.locator("button#outdoor,button.indoor").all():
        expect(button).to_be_visible()
        box = button.bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= 280
        assert box["height"] >= 44
    flow.locator("button#outdoor").click()
    dialog = flow.locator("dialog#plantDetails")
    expect(dialog).to_be_visible()
    assert dialog.evaluate("node=>node.scrollWidth<=node.clientWidth")
    page.keyboard.press("Escape")
    assert page.evaluate("calls") == []


def test_energy_flow_editor_matches_system_grouping_and_preserves_options(page):
    editor = create_config_editor(
        page,
        "climatiq-flow-card",
        {
            "type": "custom:climatiq-flow-card",
            "entity": "sensor.second_room",
            "show_metrics": False,
            "foreign_option": "keep",
        },
        multiple_rooms=True,
    )
    expect(editor.locator("select#entity")).to_have_value("sensor.second_room")
    values = editor.locator("select#entity option").evaluate_all(
        "nodes=>nodes.map(node=>node.value).filter(Boolean)"
    )
    assert set(values) == {"sensor.second_room", "sensor.other_plant"}
    expect(editor.locator("input#animate")).to_be_checked()
    assert page.evaluate("editorEvents") == []
    editor.locator("input#animate").uncheck()
    expected = {**page.evaluate("editorOriginal"), "animate": False}
    assert page.evaluate("editorEvents.at(-1).config") == expected
    assert page.evaluate("editorEvents.at(-1).bubbles") is True
    assert page.evaluate("editorEvents.at(-1).composed") is True
    editor.locator("select#entity").select_option("sensor.other_plant")
    expected["entity"] = "sensor.other_plant"
    assert page.evaluate("editorEvents.at(-1).config") == expected
    assert page.evaluate("calls") == []


def test_energy_flow_unavailable_comfort_sensor_stops_motion(page):
    flow = energy_flow_card(page)
    assert flow.locator(".moving").count() > 0
    page.evaluate("""() => {
      const sensor=hass.states['sensor.room'];
      hass.states['sensor.room']={...sensor,state:'unavailable'};
      flow.hass={...hass,states:{...hass.states}};
    }""")
    assert flow.locator(".moving").count() == 0
    expect(flow.locator('button.indoor[data-entity="sensor.room"]')).to_have_attribute(
        "data-action", "unknown"
    )
    assert page.evaluate("calls") == []


def flow_layout_scene(page, *, rooms=1):
    """Set an actual 360px card width independently of the browser viewport."""
    page.set_viewport_size({"width": 400, "height": 1100})
    flow = energy_flow_card(page)
    page.evaluate(
        """count => {
      flow.style.width='360px';
      const sensor=hass.states['sensor.room'];
      const climate=hass.states['climate.living'];
      for(let index=1;index<count;index++){
        const id='sensor.layout_room_'+index;
        const climateId='climate.layout_room_'+index;
        hass.states[id]={...sensor,entity_id:id,attributes:{...sensor.attributes,
          climate_entity:climateId,room_c:21+index/10}};
        hass.states[climateId]={...climate,attributes:{...climate.attributes,
          friendly_name:'Room '+(index+1)}};
      }
      hass.states['sensor.layout_energy']={entity_id:'sensor.layout_energy',state:'4.25',
        attributes:{climatiq_plant:'abc',climatiq_metric:'energy_today',unit_of_measurement:'kWh'}};
      flow.hass={...hass,states:{...hass.states}};
    }""",
        rooms,
    )
    assert flow.bounding_box()["width"] == pytest.approx(360)
    return flow


@pytest.mark.parametrize(
    ("language", "unit", "expected"),
    [
        ("de-DE", "°C", "6,5 °C"),
        ("en-GB", "°C", "6.5 °C"),
        ("en-US", "°F", "43.7 °F"),
        ("de-DE", "°F", "43,7 °F"),
    ],
)
def test_flow_layout_outdoor_temperature_inside_device_button(
    page, language, unit, expected
):
    flow = flow_layout_scene(page)
    page.evaluate(
        """({language,unit}) => {
      hass.locale={language};
      hass.config={...hass.config,unit_system:{temperature:unit}};
      const room=hass.states['sensor.room'];
      hass.states['sensor.room']={...room,attributes:{...room.attributes,outdoor_c:6.5}};
      flow.hass={...hass,states:{...hass.states}};
    }""",
        {"language": language, "unit": unit},
    )
    expect(flow.locator("button#outdoor")).to_contain_text(expected)
    assert page.evaluate("calls") == []


@pytest.mark.parametrize("language", ["de-DE", "en-GB"])
def test_flow_layout_uncertain_compressor_does_not_label_device_unknown(page, language):
    flow = flow_layout_scene(page)
    page.evaluate(
        """language => {
      hass.locale={language};
      hass.states['sensor.layout_monitor']={entity_id:'sensor.layout_monitor',state:'observing',
        attributes:{climatiq_plant:'abc',climatiq_metric:'plant_activity',
          compressor_state:'uncertain',defrost_state:'unknown'}};
      flow.hass={...hass,states:{...hass.states}};
    }""",
        language,
    )
    expect(flow.locator("button#outdoor")).not_to_contain_text(
        re.compile(r"Unbekannt|Unknown", re.I)
    )
    assert page.evaluate("calls") == []


def test_flow_layout_missing_outdoor_is_dash_and_real_zero_is_zero(page):
    flow = flow_layout_scene(page)
    outdoor = flow.locator("button#outdoor")
    expect(outdoor).to_contain_text("—")
    expect(outdoor).not_to_contain_text(re.compile(r"\b0\s*°"))
    page.evaluate("""() => {
      const room=hass.states['sensor.room'];
      hass.states['sensor.room']={...room,attributes:{...room.attributes,outdoor_c:0}};
      flow.hass={...hass,states:{...hass.states}};
    }""")
    expect(outdoor).to_contain_text("0 °C")
    assert page.evaluate("calls") == []


def test_flow_layout_metrics_live_inside_diagram_and_obey_show_metrics(page):
    flow = flow_layout_scene(page)
    diagram = flow.locator("#diagram")
    expect(diagram.locator("#power")).to_be_visible()
    expect(diagram.locator("#power")).to_contain_text("700 W")
    expect(diagram.locator("#energy")).to_be_visible()
    expect(diagram.locator("#energy")).to_contain_text("4,25 kWh")
    page.evaluate("flow.setConfig({entity:'sensor.room',show_metrics:false})")
    expect(diagram.locator("#power")).not_to_be_visible()
    expect(diagram.locator("#energy")).not_to_be_visible()
    page.evaluate("flow.setConfig({entity:'sensor.room',show_metrics:true})")
    expect(diagram.locator("#power")).to_be_visible()
    expect(diagram.locator("#energy")).to_be_visible()
    assert page.evaluate("calls") == []


def test_flow_layout_five_rooms_have_adjacent_columns_without_overlaps(page):
    flow = flow_layout_scene(page, rooms=5)
    rooms = flow.locator("button.indoor")
    assert rooms.count() == 5
    boxes = [button.bounding_box() for button in rooms.all()]
    assert any(
        abs(left["y"] - right["y"]) < 2 and abs(left["x"] - right["x"]) > 10
        for index, left in enumerate(boxes)
        for right in boxes[index + 1 :]
    ), "At 360px, five rooms must use at least two columns rather than one stack"
    # Include the outdoor button: no clickable equipment node may overlap another.
    boxes.append(flow.locator("button#outdoor").bounding_box())
    card = flow.bounding_box()
    for index, left in enumerate(boxes):
        assert left is not None
        assert left["x"] >= card["x"] - 1
        assert left["x"] + left["width"] <= card["x"] + card["width"] + 1
        for right in boxes[index + 1 :]:
            overlap_x = min(
                left["x"] + left["width"], right["x"] + right["width"]
            ) - max(left["x"], right["x"])
            overlap_y = min(
                left["y"] + left["height"], right["y"] + right["height"]
            ) - max(left["y"], right["y"])
            assert overlap_x <= 1 or overlap_y <= 1, (left, right)
    assert flow.evaluate("node=>node.scrollWidth<=node.clientWidth")
    assert page.evaluate("calls") == []


def test_flow_layout_exposes_minimum_grid_rows(page):
    flow_layout_scene(page, rooms=5)
    options = page.evaluate("flow.getGridOptions()")
    assert isinstance(options.get("min_rows"), (int, float)), options
    assert options["min_rows"] > 0
    assert page.evaluate("calls") == []


def test_flow_layout_extra_height_spreads_indoor_nodes(page):
    flow = flow_layout_scene(page, rooms=5)

    def vertical_spread(height):
        flow.evaluate("(node,height)=>node.style.height=height+'px'", height)
        # Allow ResizeObserver and both browser layout/paint frames to complete.
        page.evaluate(
            "() => new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))"
        )
        assert flow.bounding_box()["height"] == pytest.approx(height)
        centers = sorted(
            {
                round(box["y"] + box["height"] / 2, 1)
                for box in (
                    button.bounding_box()
                    for button in flow.locator("button.indoor").all()
                )
            }
        )
        assert len(centers) >= 2
        return centers[-1] - centers[0]

    compact = vertical_spread(520)
    expanded = vertical_spread(660)
    assert expanded > compact + 20, (compact, expanded)
    assert page.evaluate("calls") == []


def history_card(page):
    page.add_script_tag(path=str(SCRIPT.with_name("climatiq-history.js")))
    page.evaluate("""() => {
      card.remove();
      window.panel = document.createElement('climatiq-history-card');
      document.body.append(panel);
      window.requests = [];
      const now = Date.now(), iso = ms => new Date(now + ms).toISOString();
      const p = {generated_at:iso(0),interval_minutes:15,room_c:[21,21.2,21.3,21.4,21.6,21.8,22,22.2],
        mode:Array(8).fill("heat"),setpoint_c:[23,23,23,22.5,22.5,22.5,22.5,22.5],
        fan_percent:[40,20,20,20,20,20,20,20]};
      const climate = {entity_id:"climate.ac",state:"heat",last_updated:iso(-600000),
        last_changed:iso(-3600000), attributes:{temperature:23, fan_mode:"40%"}};
      const temp = {entity_id:"sensor.temp",state:"20.8",last_updated:iso(-600000)};
      const attrs = {climate_entity:"climate.ac",temperature_entity:"sensor.temp",
        min_c:20,max_c:22,native_control:true,automation_state:"active",
        mpc_plan:p,mpc_decision:{status:"active"}};
      hass.states={"sensor.first":{attributes:attrs}, "sensor.temp":temp, "climate.ac":climate,
        "sensor.second":{attributes:{...attrs,climate_entity:"climate.other",
           mpc_decision:{status:"fallback",input_issue:"power"}}},
        "climate.other":{state:"off",attributes:{temperature:26,fan_mode:"60%"}}};
      hass.callApi=async(method,url)=>{
        requests.push([method,url]);
        return [[{...climate,last_updated:iso(-3600000),attributes:{temperature:24,fan_mode:"60%"}},climate],
                [{...temp,last_updated:iso(-3600000),state:"20.0"},temp]];
      };
      panel.setConfig({rooms:[{name:"EG",entity:"sensor.first"},{name:"OG",entity:"sensor.second"}]});
      panel.hass=hass;
    }""")


def test_history_card_controls_and_plan(page):
    history_card(page)
    expect(page.locator("#readout")).to_contain_text("22,2 °C")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    requests = page.evaluate("requests")
    assert len(requests) == 1 and requests[0][0] == "GET"
    assert "significant_changes_only=0" in requests[0][1]
    assert "climate.ac" in requests[0][1]
    expect(page.locator("path[stroke-dasharray]")).to_have_count(3)
    svg = page.locator("svg")
    svg.press("ArrowRight")
    expect(page.locator("#readout")).to_contain_text("Raum 21,0 °C")
    expect(page.locator("#readout")).to_contain_text("Lüfter 20 %")
    svg.press("ArrowLeft")
    svg.press("ArrowLeft")
    expect(page.locator("#readout")).to_contain_text("Soll 24,0 °C")
    expect(page.locator("#readout")).to_contain_text("Lüfter 60 %")
    page.get_by_text("24 h", exact=True).click()
    page.locator("[data-room='1']").click()
    expect(page.locator("#readout")).to_contain_text("Leistungsmessung")
    expect(page.locator("path[stroke-dasharray]")).to_have_count(0)
    expect(page.locator("[data-room='1']")).to_contain_text("Aus")
    expect(page.locator("[data-room='1']")).not_to_contain_text("26,0")
    page.locator("[data-room='0']").click()
    assert len(page.evaluate("requests")) == 3
    assert page.evaluate("calls") == []


def test_history_card_stale_plan_and_recorder_failure(page):
    history_card(page)
    page.evaluate("""() => {
      hass.states["sensor.first"]={attributes:{...hass.states["sensor.first"].attributes,
        mpc_plan:{...hass.states["sensor.first"].attributes.mpc_plan,generated_at:"2020-01-01"}}};
      hass.callApi = async()=>{throw new Error("recorder offline")};
      panel.hass=hass;
    }""")
    page.get_by_text("12 h", exact=True).click()
    expect(page.locator("footer")).to_contain_text("nicht geladen")
    expect(page.locator("#readout")).to_contain_text("zu alt")
    expect(page.locator("path[stroke-dasharray]")).to_have_count(0)
    assert page.evaluate("calls") == []


def test_performance_card_separates_uncertainty_and_scopes(page):
    overview = system_metrics(page)
    page.evaluate("""() => {
        for(const [metric, extra] of Object.entries({
          comfort_24h:{home:{within_pct:96.5},coverage_pct:81},
          building_model_60m:{mae_c:0.14,persistence_mae_c:0.23},
          savings_7d:{comparison_quality:"within_validation_error",savings_kwh_7d:3,validation_error_kwh_7d:5}
        })) {
          const id="sensor."+metric;
          hass.states[id]={entity_id:id,state:"1",attributes:{climatiq_plant:"abc",climatiq_metric:metric,...extra}};
        }
        hass.states["sensor.zone"]={entity_id:"sensor.zone",state:"0",attributes:{climatiq_plant:"abc",climatiq_metric:"comfort_24h",scope:"zone"}};
        overview.hass=hass;
    }""")
    expect(overview.locator("#comfortResult")).to_contain_text("96,5 %")
    expect(overview.locator("#modelResult")).to_contain_text("0,14 K")
    expect(overview.locator("#comparisonResult")).to_contain_text("innerhalb")
    page.evaluate("""() => {
        Object.assign(hass.states["sensor.savings_7d"].attributes,{comparison_quality:"estimated",savings_kwh_7d:-8});
        overview.hass=hass;
    }""")
    expect(overview.locator("#comparisonResult")).to_contain_text("8 kWh mehr")
    page.evaluate('overview.setConfig({entity:"sensor.room",show_metrics:false})')
    expect(overview.locator("#results")).not_to_be_visible()


@pytest.mark.parametrize(
    "language,title,amount,warning",
    [
        (
            "de-DE",
            "Virtuelle Referenz (7 Tage)",
            "-1,25 kWh",
            "Stromunterschied innerhalb des Modellfehlers",
        ),
        (
            "en-US",
            "Virtual reference (7 days)",
            "-1.25 kWh",
            "Electricity difference within model error",
        ),
    ],
)
def test_virtual_reference_card(page, language, title, amount, warning):
    overview = system_metrics(page, language)
    section = overview.locator("#virtualReference")
    expect(section).not_to_be_visible()
    page.evaluate("""() => {
      const attributes = {
        climatiq_metric:"reference_status", climatiq_plant:"other", tracking:"observing",
        actual_kwh:12.25, reference_kwh:11, savings_kwh:-1.25,
        savings_pct:-11.36, savings_eur:0, cost_status:"comparable", coverage_pct:90,
      };
      hass.states["sensor.renamed_reference"] = {
        entity_id:"sensor.renamed_reference", state:"comparable", attributes,
      };
      overview.hass=hass;
    }""")
    expect(section).not_to_be_visible()
    page.evaluate("""() => {
      hass.states["sensor.renamed_reference"].attributes.climatiq_plant="abc";
      hass.states["sensor.weather"] = {
        entity_id:"sensor.weather", state:"5",
        attributes:{climatiq_plant:"abc", climatiq_metric:"savings_7d",
          comparison_quality:"estimated", savings_kwh_7d:3},
      };
      overview.hass=hass;
    }""")
    expect(section.get_by_role("heading", name=title)).to_be_visible()
    expect(overview.locator("#comparisonResult")).to_be_visible()
    expect(section.locator("#virtualReferenceSavings")).to_contain_text(amount)
    expect(section.locator("#virtualReferenceCost")).to_have_text("0 €")
    expect(section.locator("#virtualReferenceCoverage")).to_contain_text("90 %")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.evaluate("""() => {
      hass.states["sensor.renamed_reference"].state="uncertain";
      overview.hass=hass;
    }""")
    expect(section.locator("#virtualReferenceStatus")).to_contain_text(warning)
    expect(section.locator("#virtualReferenceSavings")).not_to_be_visible()
    expect(section.locator("#virtualReferenceCost")).to_have_text("0 €")
    page.evaluate("""() => {
      hass.states["sensor.renamed_reference"].attributes.cost_status="no_price";
      overview.hass=hass;
    }""")
    expect(section.locator("#virtualReferenceCost")).not_to_be_visible()
    expect(section.locator("#virtualReferenceModel")).to_be_visible()
    page.evaluate("""() => {
      hass.states["sensor.renamed_reference"].state="unavailable";
      overview.hass=hass;
    }""")
    expect(section).not_to_be_visible()
    page.evaluate("""() => {
      hass.states["sensor.renamed_reference"].state="comparable";
      overview.setConfig({entity:"sensor.room",show_metrics:false});
    }""")
    expect(section).not_to_be_visible()


@pytest.mark.parametrize(
    "language,title,empty",
    [
        ("de-DE", "Prognosegüte", "Noch keine Messungen"),
        ("en-US", "Forecast accuracy", "No observations yet"),
    ],
)
def test_forecast_quality_sparse(page, language, title, empty):
    overview = system_metrics(page, language=language)
    assert not overview.locator("#forecastQuality").is_visible()
    page.evaluate(
        """language => {
      hass.locale={language};
      for (const [kind,state,samples,skill] of [['setpoint','0.4',12,25],['fan','unknown',0,null],['heating','0.04',96,10]]) {
        const id='sensor.forecast_'+kind;
        hass.states[id]={entity_id:id,state,attributes:{climatiq_plant:'abc',climatiq_metric:'forecast_'+kind,samples,skill_pct:skill}};
      }
      overview.hass={...hass,states:{...hass.states}};
    }""",
        language,
    )
    section = overview.locator("#forecastQuality")
    assert section.is_visible()
    assert section.locator("h3").inner_text() == title
    rows = section.locator("#forecastQualityRows > div")
    assert rows.count() == 3
    assert "96" in rows.nth(2).inner_text()
    assert "12" in rows.nth(0).inner_text()
    assert "25" in rows.nth(0).inner_text()
    assert empty in rows.nth(1).inner_text()


def test_history_card_locale_changes_without_state_change(page):
    page.clock.set_fixed_time("2026-03-29T00:47:19Z")
    history_card(page)
    page.evaluate("""() => {
      panel.hass = {...hass, language:"en", config:{...hass.config,time_zone:"Europe/Berlin"},
        locale:{language:"en",time_format:"24",time_zone:"server",number_format:"comma_decimal"}};
    }""")
    assert page.locator("nav").get_attribute("aria-label") == "Room"
    assert "arrow keys" in page.locator("svg").get_attribute("aria-label")
    assert "04:47" in page.locator("#readout").inner_text()
    assert "22.2 °C" in page.locator("#readout").inner_text()
    assert "Shared room sensor" in page.locator("footer").inner_text()
    page.locator("svg").press("ArrowLeft")
    assert "01:32" in page.locator("#readout").inner_text()
    page.evaluate("""() => {
      panel.hass = {...panel._hass, locale:{language:"en",time_format:"12",time_zone:"local",
        number_format:"decimal_comma"}};
    }""")
    local = page.evaluate("""new Intl.DateTimeFormat("en",{hour:"numeric",minute:"2-digit",
          hourCycle:"h12"}).format(Date.now()-900000)""")
    assert local in page.locator("#readout").inner_text()
    assert "Target 24,0 °C" in page.locator("#readout").inner_text()
    assert page.evaluate("calls") == []


def test_history_card_climate_only(page):
    history_card(page)
    page.evaluate("""() => {
      for (const id of ["sensor.first","sensor.second"]) {
        const a = {...hass.states[id].attributes, automation_state:"disconnected",native_control:false};
        delete a.temperature_entity;
        delete a.mpc_plan;
        delete a.mpc_decision;
        hass.states[id]={attributes:a};
      }
      panel.hass=hass;
    }""")
    assert "filter_entity_id=climate.ac&" in page.evaluate("requests.at(-1)[1]")
    page.locator("svg").press("ArrowLeft")
    assert "Soll 24,0 °C · Lüfter 60 %" in page.locator("#readout").inner_text()
    assert "Gemeinsamer" not in page.locator("footer").inner_text()
    assert "unvollständig" not in page.locator("footer").inner_text()
    assert page.evaluate("calls") == []


def test_history_card_pause_only_when_paused(page):
    history_card(page)
    page.evaluate("""() => {
      hass.states["sensor.first"]={attributes:{native_control:false,automation_state:"disconnected"}};
      hass.states["sensor.second"]={attributes:{native_control:true,automation_state:"paused"}};
      panel.hass=hass;
    }""")
    assert "Pause" not in page.locator("[data-room='0']").inner_text()
    assert "Pause" in page.locator("[data-room='1']").inner_text()


def test_history_card_fahrenheit_and_midpoint(page):
    history_card(page)
    page.evaluate("""() => {
      hass.states["sensor.first"]={attributes:{temperature_entity:"sensor.temp",climate_entity:"climate.ac",
        min_c:20,max_c:22,automation_state:"disconnected"}};
      hass.states["sensor.temp"]={state:"69.7",attributes:{unit_of_measurement:"°F"}};
      hass.states["climate.ac"]={state:"heat",attributes:{temperature:72,unit_of_measurement:"°F"}};
      hass.callApi=async()=>[];
      panel.setConfig({rooms:[{name:"EG",entity:"sensor.first"}],outdoor:"sensor.temp"});
      panel.hass=hass;
    }""")
    assert "69,7 °F" in page.locator(".metrics").inner_text()
    room = page.locator("[data-room='0']")
    assert "72,0 °F" in room.inner_text()
    assert room.locator(".alert").count() == 0
    assert "68,0–71,6 °F" in page.locator("#range").inner_text()
    assert "69,7 °F" in page.locator("svg").text_content()
    # Band 68–71.6 gives padded limits 67.5 and 72.0.
    assert "69,75" in page.locator("svg").text_content()


@pytest.mark.parametrize("check", ["time", "tick"])
def test_history_card_server_time_and_mid_tick(page, check):
    page.clock.set_fixed_time("2026-03-29T00:47:19Z")
    history_card(page)
    page.evaluate("""() => {
      hass.config.time_zone="Asia/Kathmandu";
      hass.states["sensor.first"]={attributes:{...hass.states["sensor.first"].attributes,
        max_c:22.7,mpc_decision:{status:"fallback"}}};
      panel.hass=hass;
    }""")
    page.locator("svg").press("ArrowLeft")
    if check == "time":
        expected = page.evaluate("""new Intl.DateTimeFormat("de", {hour:"numeric", minute:"2-digit",
            hourCycle:"h23", timeZone:"Asia/Kathmandu"}).format(Date.now()-900000)""")
        assert page.locator("#readout").inner_text().startswith(expected)
        return
    # The padded axis runs from 19.5 to 23.0.
    assert "21,25" in page.locator("svg").text_content()


@pytest.mark.parametrize(
    ("language", "label", "current", "past"),
    [
        ("en", "Device reading", "21.4 °C", "19.6 °C"),
        ("de", "Gerätefühler", "21,4 °C", "19,6 °C"),
    ],
)
def test_history_card_device_temperature_without_room_sensor(
    page, language, label, current, past
):
    history_card(page)
    page.evaluate(
        """language => {
      const now = Date.now(), iso = seconds => new Date(now - seconds * 1000).toISOString();
      const climate = {...hass.states["climate.ac"], state:"off", last_updated:iso(587),
        attributes:{temperature:23, current_temperature:21.4, temperature_unit:"°C"}};
      hass.states["climate.ac"] = climate;
      hass.states["sensor.first"] = {attributes:{climate_entity:"climate.ac",
        temperature_entity:null, min_c:20, max_c:22, automation_state:"disconnected"}};
      hass.callApi = async (method,url) => {
        requests.push([method,url]);
        return [[{...climate,state:"heat",last_updated:iso(3617),
          attributes:{temperature:24,current_temperature:19.6,fan_mode:"60%"}}, climate]];
      };
      panel.hass = {...hass,language};
    }""",
        language,
    )
    room = page.locator("[data-room='0']")
    assert current in room.inner_text()
    assert label in room.inner_text()
    assert room.locator(".alert").count() == 0
    svg = page.locator("svg")
    assert label in svg.get_attribute("aria-label")
    assert label in svg.text_content()
    assert svg.locator("path[data-series='temp']").count() == 1
    svg.press("ArrowLeft")
    assert f"{label} {past}" in page.locator("#readout").inner_text()
    page.evaluate("""() => {
      const climate = hass.states["climate.ac"];
      hass.states["climate.ac"] = {...climate,last_updated:new Date().toISOString(),
        attributes:{...climate.attributes,current_temperature:22.3}};
      panel.hass = {...panel._hass,states:hass.states};
    }""")
    assert room.locator(".alert").count() == 1
    assert page.evaluate("calls") == []


@pytest.mark.parametrize(
    ("unit", "value", "expected"),
    [("W", "1403.2", "1.403 W"), ("kW", "1.4032", "1,40 kW")],
)
def test_history_card_power_precision(page, unit, value, expected):
    history_card(page)
    page.evaluate(
        """([unit,value]) => {
      hass.states["sensor.power"] = {state:value,attributes:{unit_of_measurement:unit}};
      panel.setConfig({...panel.config,power:"sensor.power"});
    }""",
        [unit, value],
    )
    assert page.locator(".metrics strong").first.inner_text() == expected


def test_day_history(page):
    history_card(page)
    page.evaluate("""() => {
      const p=hass.states["sensor.first"].attributes.mpc_plan;
      p.durations_minutes=[...Array(8).fill(15),...Array(22).fill(60)];
      for(let h=3; h<=24; h++) {
        p.room_c.push(20+h/10); p.setpoint_c.push(22); p.mode.push("heat"); p.fan_percent.push(20);
      }
      panel.hass={...hass};
    }""")
    for hours in (6, 12, 24):
        page.get_by_text(f"{hours} h", exact=True).click()
        expect(page.locator("path[stroke-dasharray]")).to_have_count(3)
        assert page.evaluate("panel.view.plan.rows.length") == 8 + hours - 2
        assert page.evaluate("panel.view.plan.rows.at(-1).temp") == 20 + hours / 10


def test_consumption_headline(page):
    overview = system_metrics(page, language="en-US")
    page.evaluate("""() => {
      hass.states["sensor.renamed"]={entity_id:"sensor.renamed",state:"446.8",attributes:{climatiq_plant:"abc",climatiq_metric:"consumption_forecast",unit_of_measurement:"W"}};
      overview.hass={...hass,states:{...hass.states}};
    }""")
    expect(overview.locator("#consumptionForecast")).to_have_text(
        "Consumption forecast 446.8 W", timeout=1000
    )


def test_history_cost_horizon(page):
    history_card(page)
    for hours in (2, 24):
        page.evaluate(
            """hours => {
            Object.assign(hass.states["sensor.first"].attributes.mpc_decision,
                {horizon_hours:24, energy_kwh:12, cost_eur:1.23, cost_horizon_h:hours});
            panel.hass={...hass,states:{...hass.states,"sensor.first":{...hass.states["sensor.first"]}}};
        }""",
            hours,
        )
        expect(page.locator("footer")).to_contain_text(
            f"1,23 € ({hours} h)", timeout=1000
        )


def why_card(page, language="de", dark=False, width=360, height=850):
    """A living room with fictional entities. ``change`` merges new attributes."""
    page.clock.set_fixed_time("2026-01-14T15:40:00Z")
    page.set_viewport_size({"width": width, "height": height})
    page.add_script_tag(path=str(SCRIPT.with_name("climatiq-history.js")))
    page.evaluate(
        """({language,dark}) => {
      card.remove();
      const iso = s => new Date(Date.now() + s*1000).toISOString();
      const row = value => Array(8).fill(value);
      window.plan = {generated_at:iso(-20),interval_minutes:15,room_c:[21.4,21.3,21.3,21.4,21.6,21.7,21.9,22],
        setpoint_c:[22,22,22.5,22.5,22.5,22.5,22.5,22.5],fan_percent:row(20),mode:row("heat")};
      window.attrs = {climatiq_system:"abc",system_name:"System",climate_entity:"climate.living",
        temperature_entity:"sensor.living_temperature",min_c:21,max_c:23,room_c:21.5,native_control:true,
        automation_state:"active",pause_until:null,
        building_model:{selected_forecast_c:{15:21.4,30:21.2,60:20.9,120:20.6},
          quality:{60:{samples:48,mae_c:0.21,persistence_mae_c:0.34}}},
        last_readback:{requested_c:22,observed_c:22,result:"confirmed",at:iso(-3600)},
        fan_decision:{reason:"mpc"},economic_decision:{action:"hold",reason:"no_forecast_need",control_enabled:true,relay:"idle"},
        short_cycling:{status:"collecting",evidence:0,drive_zones_k:[]},
        mpc_decision:{status:"active",reason:"hold",change:{},entity:null},mpc_plan:plan};
      const states = {
        "sensor.room":{entity_id:"sensor.room",state:"within",last_updated:iso(-20),attributes:attrs},
        "climate.living":{entity_id:"climate.living",state:"heat",attributes:{friendly_name:"Wohnzimmer",temperature:22,fan_mode:"20%"}},
        "sensor.meter":{entity_id:"sensor.meter",state:"unavailable",attributes:{friendly_name:"Example power meter"}}};
      window.why = document.createElement("climatiq-why-card");
      document.body.append(why);
      window.renders = 0;
      const update = why.update.bind(why);
      why.update = () => {renders++; update();};
      window.why_hass = {states,language,config:{unit_system:{temperature:"°C"},time_zone:"UTC"},themes:{darkMode:dark}};
      window.change = (attributes = {}, climate = {}, state = "within") => {
        const next = {...attrs,...attributes};
        for (const key of Object.keys(next)) if (next[key] === undefined) delete next[key];
        why_hass.states = {...states,
          "sensor.room":{...states["sensor.room"],state,attributes:next},
          "climate.living":{...states["climate.living"],...climate,
            attributes:{...states["climate.living"].attributes,...climate.attributes}}};
        why.hass = {...why_hass};
      };
      why.setConfig({entity:"sensor.room"});
      change();
    }""",
        {"language": language, "dark": dark},
    )
    return page.locator("climatiq-why-card")


WHY_POWER = {
    "mpc_decision": {
        "status": "fallback",
        "reason": "inputs",
        "input_issue": "power",
        "input_entity": "sensor.meter",
    },
    "fan_decision": {"reason": "observing"},
}
WHY_OBSERVED = {
    "short_cycling": {
        "status": "detected",
        "evidence": 3.4,
        "drive_zones_k": [[-0.875, -0.375]],
    }
}


def test_why_card_planning_paused_names_the_missing_input(page):
    why = why_card(page)
    page.evaluate("a => change({...a,mpc_plan:undefined})", WHY_POWER)
    expect(why.locator("#say")).to_have_text(
        "Hält 22,0 °C. Vorausplanen geht gerade nicht."
    )
    alert = why.locator("#why .alert")
    expect(alert).to_contain_text("Der Stromzähler der Klimaanlage liefert keinen")
    expect(alert).to_contain_text("regelt ClimatIQ nur nach der Raumtemperatur")
    issue = why.locator("li", has_text="Stromzähler ohne aktuellen Wert")
    expect(issue).to_contain_text("Example power meter")
    expect(issue.get_by_role("img", name="Achtung")).to_have_count(1)
    expect(why.locator("#checks")).to_contain_text("Keine Pause durch Handbedienung")
    expect(why.locator("#caption")).to_contain_text("keine Messung")
    expect(why.locator("#caption")).to_contain_text("so weiterlaufen")
    assert page.evaluate("calls") == []


def test_why_card_plans_ahead(page):
    why = why_card(page)
    expect(why.locator("#name")).to_have_text("Wohnzimmer")
    expect(why.locator("#time")).to_have_text("Stand 15:39")
    expect(why.locator("#say")).to_have_text("Will gegen 16:15 Uhr stärker heizen.")
    expect(why.locator("#why")).to_contain_text("Ohne Änderung läge der Raum")
    expect(why.locator("#why")).to_contain_text("in 60 Minuten unter 21,0 °C")
    expect(why.locator("#why .alert")).to_have_count(0)
    expect(why.locator("#plot")).to_contain_text("22,0 → 22,5 °C")
    expect(why.locator("#caption")).to_have_text(
        "Gestrichelt: Plan von ClimatIQ, keine Messung."
    )
    checks = why.locator("#checks")
    expect(checks).to_contain_text("21,0 bis 23,0 °C")
    expect(checks).to_contain_text("Teil der Planung")
    expect(checks).to_contain_text("Vorheizen laut Vorhersage nicht nötig")
    expect(checks).to_contain_text("Gerät hat Sollwert bestätigt")
    assert (
        "Takt" not in why.locator("ha-card").inner_text()
        and "An und Aus" not in why.locator("ha-card").inner_text()
    )
    why.locator("summary").click()
    expect(why.locator("#accuracy")).to_contain_text("0,21 °C daneben")
    expect(why.locator("#accuracy")).to_contain_text("eigenes Modell")


def test_why_card_short_cycling_is_only_an_observation(page):
    why = why_card(page)
    before = why.locator("#say").inner_text(), why.locator("#why").inner_text()
    expect(why.locator("li")).to_have_count(4)
    page.evaluate("a => change(a)", WHY_OBSERVED)
    learned = why.locator("li", has_text="Gelernt: häufiges An und Aus")
    expect(learned).to_contain_text("Bei diesem Gerät früher beobachtet")
    assert "0,88" not in learned.inner_text() and "0.875" not in learned.inner_text()
    # It never changes what the card says ClimatIQ is doing.
    assert before == (
        why.locator("#say").inner_text(),
        why.locator("#why").inner_text(),
    )
    for status in ("avoiding", "future_code"):
        page.evaluate("status => change({short_cycling:{status}})", status)
        text = why.locator("ha-card").inner_text()
        assert "Zurzeit keine Aussage möglich" in text
        assert status not in text and "Gelernt" not in text
    page.evaluate("change({short_cycling:undefined})")
    expect(why.locator("li")).to_have_count(4)


@pytest.mark.parametrize(
    "decision,say",
    [
        (
            {"reason": "more_heat", "change": {"setpoint_c": 22.5}},
            "Stellt das Gerät auf 22,5 °C.",
        ),
        ({"reason": "quieter", "change": {"fan": 10}}, "Stellt den Lüfter leiser."),
        ({"reason": "new", "change": {"fan": 10}}, "Passt den Lüfter an."),
        ({"reason": "fan_trial", "change": {"fan": 40}}, "Probiert eine Lüfterstufe"),
        (
            {
                "reason": "more_heat",
                "change": {"setpoint_c": 25},
                "entity": "climate.other",
            },
            "Will gegen 16:15 Uhr stärker heizen.",
        ),
    ],
)
def test_why_card_decision_belongs_to_its_room(page, decision, say):
    why = why_card(page)
    page.evaluate(
        "d => change({mpc_decision:{status:'active',entity:'climate.living',...d}})",
        decision,
    )
    expect(why.locator("#say")).to_contain_text(say)


@pytest.mark.parametrize(
    "attributes,climate,say,detail",
    [
        (
            {"native_control": None, "automation_state": "disconnected"},
            {},
            "beobachtet nur",
            "bestimmst du",
        ),
        (
            {
                "shadow_control": True,
                "shadow_state": "proposed",
                "shadow_setpoint_c": 22.5,
            },
            {},
            "Schattenmodus",
            "würde 22,5 °C einstellen",
        ),
        (
            {
                "automation_state": "paused",
                "pause_until": "2026-01-14T16:10:00+00:00",
            },
            {},
            "Pausiert",
            "bis 16:10 Uhr nicht",
        ),
        (
            {
                "automation_state": "paused",
                "pause_until": "2026-01-14T16:10:00+00:00",
                "resume_required": True,
            },
            {"state": "off"},
            "Pausiert",
            "an die Automatik zurückgibst",
        ),
        ({}, {"state": "off"}, "ist aus", "nicht von selbst"),
        ({}, {"state": "cool"}, "Betriebsart", "nur Geräte im Heizbetrieb"),
        ({}, {"state": "unavailable"}, "meldet sich nicht", "Einstellungen"),
        ({"automation_state": "holding"}, {}, "Hält 22,0 °C", "keine neue Temperatur"),
        (
            {"automation_state": "blocked", "automation_reason": "unverified_device"},
            {},
            "Wartet auf das Innengerät",
            "nicht bestätigt",
        ),
        ({"automation_state": "other"}, {}, "ClimatIQ wartet", "Bestätigung"),
        (
            {"control_requires_confirmation": True},
            {},
            "gesperrt",
            "keine andere Regelung",
        ),
    ],
)
def test_why_card_control_states(page, attributes, climate, say, detail):
    why = why_card(page)
    page.evaluate("([a,c]) => change(a,c)", [attributes, climate])
    expect(why.locator("#say")).to_contain_text(say)
    expect(why.locator("#why")).to_contain_text(detail)
    assert (
        "undefined" not in why.locator("ha-card").inner_text()
        and "NaN" not in why.locator("ha-card").inner_text()
    )


@pytest.mark.parametrize("language", ["de-DE", "en-US"])
def test_why_card_unknown_codes_stay_neutral(page, language):
    why = why_card(page, language)
    # "constructor" would match an object's prototype.
    for code in ("future_code", "constructor", None, 7):
        page.evaluate(
            """code => change({mpc_plan:undefined,automation_state:"active",
          mpc_decision:{status:"fallback",reason:code,input_issue:code,sub_reason:code},
          fan_decision:{reason:code},economic_decision:{reason:code,relay:code},
          last_readback:{result:code},short_cycling:{status:code}}, {}, String(code))""",
            code,
        )
        text = why.locator("ha-card").inner_text()
        for raw in ("future_code", "constructor", "function", "undefined", "null"):
            assert raw not in text
        assert ("Den genauen Grund" if language == "de-DE" else "exact reason") in text
        assert why.locator("li small").evaluate_all(
            "nodes => nodes.every(node => node.textContent.trim())"
        )


def test_why_card_missing_data(page):
    why = why_card(page)
    page.evaluate("""() => {
      why_hass.states = {};
      why.hass = {...why_hass};
    }""")
    expect(why.locator("#say")).to_have_text("ClimatIQ-Sensor nicht gefunden.")
    expect(why.locator("#facts")).not_to_be_visible()
    page.evaluate("change({}, {}, 'unavailable')")
    expect(why.locator("#say")).to_have_text("Gerade keine Daten von ClimatIQ.")
    page.evaluate("""() => {
      for (const key of Object.keys(attrs)) if (!["climatiq_system","climate_entity"].includes(key)) delete attrs[key];
      change({}, {}, "unknown");
    }""")
    expect(why.locator("#say")).to_have_text("ClimatIQ beobachtet nur.")
    expect(why.locator("#checks")).to_contain_text("Komfort nicht bewertbar")
    expect(why.locator("#chart")).not_to_be_visible()
    page.evaluate("change({native_control:true,automation_state:'active'})")
    expect(why.locator("#say")).to_have_text("Hält 22,0 °C.")
    expect(why.locator("#why")).to_contain_text("gemessenen Raumtemperatur")


def test_why_card_stale_plan_is_not_shown(page):
    why = why_card(page)
    page.evaluate("change({mpc_plan:{...plan,generated_at:'2026-01-14T15:30:00Z'}})")
    expect(why.locator("#why .alert")).to_contain_text("kein aktueller Plan")
    expect(why.locator("#plot")).not_to_contain_text("→")


def test_why_card_brief_priority_does_not_claim_this_room(page):
    why = why_card(page)
    page.evaluate("""change({mpc_plan:undefined,mpc_decision:{status:"fallback",
      reason:"emergency_correction",sub_reason:"prolonged_cold"}})""")
    expect(why.locator("#say")).to_have_text(
        "Hält 22,0 °C. Die Planung setzt kurz aus."
    )
    expect(why.locator("#why")).to_have_text(
        "Ein Raum war länger als 30 Minuten zu kühl."
    )


def test_why_card_admits_a_weak_forecast(page):
    why = why_card(page)
    page.evaluate(
        """a => {
      window.quality = (samples,mae_c,persistence_mae_c) => change({...a,mpc_plan:undefined,
        building_model:{...attrs.building_model,quality:{60:{samples,mae_c,persistence_mae_c}}}});
      quality(48,0.4,0.3);
    }""",
        WHY_POWER,
    )
    expect(why.locator("#caption")).to_contain_text("Derzeit nicht besser")
    expect(why.locator("#accuracy")).to_contain_text("derzeit nicht besser")
    page.evaluate("quality(5,0.1,0.3)")
    expect(why.locator("#caption")).to_contain_text("steht noch nicht fest")
    expect(why.locator("#accuracy")).to_contain_text("5 von mindestens 12")


def test_why_card_escapes_names(page):
    why = why_card(page)
    page.evaluate(
        """a => {
      const evil = '<img src=x onerror="window.hacked=1">';
      why_hass.states["sensor.meter"].attributes.friendly_name = evil;
      attrs.mpc_decision = {...a.mpc_decision};
      change({}, {attributes:{friendly_name:evil,fan_mode:evil}});
    }""",
        WHY_POWER,
    )
    expect(why.locator("#name")).to_contain_text("<img src=x")
    assert why.locator("img").count() == 0
    assert page.evaluate("window.hacked") is None


def test_why_card_english_and_fahrenheit(page):
    why = why_card(page, "en")
    expect(why.locator("#say")).to_contain_text("Plans to heat more at about ")
    expect(why.locator("#checksTitle")).to_have_text("What matters right now")
    page.evaluate("""() => {
      why_hass.config = {...why_hass.config,unit_system:{temperature:"°F"}};
      change({}, {attributes:{temperature:71.6}});
    }""")
    expect(why.locator("#checks")).to_contain_text("69.8 to 73.4 °F")
    expect(why.locator("#accuracy")).to_contain_text("0.38 °F")
    assert not re.search(
        "[äöüß]", why.locator("ha-card").inner_text().replace("Wohnzimmer", "")
    )


@pytest.mark.parametrize("width", [320, 360, 430, 1000])
@pytest.mark.parametrize("language", ["de", "en"])
def test_why_card_fits_its_width(page, width, language):
    why = why_card(page, language, width=width)
    for attributes in ({}, {**WHY_POWER, "mpc_plan": None}, WHY_OBSERVED):
        page.evaluate("a => change(a)", attributes)
        expect(why.locator("#plot svg")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert why.evaluate("""node => {
          const {left,right} = node.getBoundingClientRect();
          return [...node.shadowRoot.querySelectorAll("h2,p,li *,svg text,summary")].every(e => {
            const box = e.getBoundingClientRect();
            return box.left >= left - 1 && box.right <= right + 1;
          });
        }""")


def test_why_card_dark_theme_keyboard_and_render_guard(page):
    why = why_card(page, dark=True)
    assert why.evaluate("node => getComputedStyle(node).colorScheme") == "dark"
    page.evaluate("a => change(a)", WHY_POWER)
    dark = why.locator("#why svg").evaluate("node => getComputedStyle(node).color")
    summary = why.locator("summary")
    summary.focus()
    page.keyboard.press("Enter")
    expect(why.locator("#accuracy")).to_be_visible()
    page.evaluate("""() => {
      window.nodes = [...why.shadowRoot.querySelectorAll("#say,#checks li,#plot svg")];
      renders = 0;
      why_hass.states = {...why_hass.states,"sensor.unrelated":{state:"1",attributes:{}}};
      why.hass = {...why_hass};
    }""")
    assert page.evaluate("renders") == 0
    page.evaluate("a => change({...a,evidence:1})", WHY_POWER)
    assert page.evaluate("renders") == 1
    assert page.evaluate("nodes.every(node => node.isConnected)")
    expect(summary).to_be_focused()
    expect(why.locator("#accuracy")).to_be_visible()
    page.evaluate("why.hass = {...why_hass,themes:{darkMode:false}}")
    light = why.locator("#why svg").evaluate("node => getComputedStyle(node).color")
    assert light != dark


def test_why_card_picker_and_editor(page):
    page.add_script_tag(path=str(SCRIPT.with_name("climatiq-history.js")))
    kind = "climatiq-why-card"
    assert page.evaluate(
        "kind => customCards.filter(c => c.type === kind).length", kind
    )
    assert (
        page.evaluate("kind => customElements.get(kind).getStubConfig(hass)", kind)
    ) == {"entity": "sensor.room"}
    editor = create_config_editor(page, kind)
    expect(editor.locator("select#entity")).to_have_value("sensor.room")
    expect(editor.locator("#label")).to_have_text("Raum")
    for option in ("show_defrost", "animate", "show_metrics"):
        expect(editor.locator("#" + option)).not_to_be_visible()
    editor.locator("select#entity").select_option("sensor.other_plant")
    assert page.evaluate("editorEvents[0].config.entity") == "sensor.other_plant"
    with pytest.raises(Exception, match="entity must be sensor.xxx"):
        page.evaluate(
            "kind => document.createElement(kind).setConfig({entity:'light.x'})", kind
        )


def test_why_card_switched_off_unit_is_no_paused_planning(page):
    """MPC runs, there is just nothing to plan for a unit that is off."""
    why = why_card(page)
    page.evaluate("change({}, {state:'off'})")
    expect(why.locator("#say")).to_have_text("Das Innengerät ist aus.")
    expect(why.locator("#checks")).not_to_contain_text("Vorausplanung pausiert")
    expect(why.get_by_role("img", name="Achtung")).to_have_count(0)
    # A missing input still matters: ClimatIQ may have to start the unit.
    page.evaluate("a => change({...a,mpc_plan:undefined}, {state:'off'})", WHY_POWER)
    expect(why.locator("#checks")).to_contain_text("Stromzähler ohne aktuellen Wert")
