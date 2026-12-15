from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

SCRIPT = (
    Path(__file__).resolve().parents[1] / "custom_components/climatiq/climatiq-card.js"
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
