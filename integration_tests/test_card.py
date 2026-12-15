from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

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
    assert not page.locator("#details").is_visible()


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
    assert page.evaluate("calls") == []


def automation(page, state, pause="2026-12-15T18:30:00+01:00"):
    page.evaluate(
        """([state, pause]) => {
        const sensor=hass.states['sensor.room'];
        hass.states['sensor.room']={...sensor, attributes:{...sensor.attributes,
          automation_state:state, pause_until:pause}};
        card.hass={...hass,states:{...hass.states}};
    }""",
        [state, pause],
    )


@pytest.mark.parametrize("language", ["de", "en"])
def test_feedback_without_controller(page, language):
    page.evaluate(
        """language => {
        delete hass.states['climate.living'];
        card.setConfig({entity:'sensor.room',language});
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
def test_automation_states_and_resume(page, language):
    page.evaluate(
        "language => card.setConfig({entity:'sensor.room',language})", language
    )
    page.locator(".summary").click()
    for state in ["disconnected", "excluded", "blocked", "active", "unexpected"]:
        automation(page, state)
        assert not page.locator("#resume").is_visible()
        page.evaluate("card.shadowRoot.getElementById('resume').click()")
    assert page.evaluate("calls") == []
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
        card.setConfig({entity:"sensor.room",language:"en"});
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
    page.evaluate(
        "language => card.setConfig({entity:'sensor.room',language})", language
    )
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
    page.evaluate(
        "language => card.setConfig({entity:'sensor.room',language})", language
    )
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
        "hass.config={unit_system:{temperature:'°F'}}; card.setConfig({entity:'sensor.room',language:'en'})"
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
