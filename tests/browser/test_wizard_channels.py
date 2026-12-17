"""Exercise the actual Lit wizard in Chromium. No Home Assistant or MQTT network access."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

COMPONENT = Path(__file__).resolve().parents[2] / "custom_components" / "sber_mqtt_bridge"
WWW = COMPONENT / "www"
CHANNELS = [f"light.tz3000_09gto2zn_ts0013_channel_{n}" for n in (1, 2, 3)]


@pytest.fixture(scope="module")
def browser():
    """Run a single headless browser for the module."""
    with sync_playwright() as runtime, runtime.chromium.launch() as chromium:
        yield chromium


@pytest.fixture
def wizard(browser):
    """Serve only local modules and pass a device with three outputs and a setting."""
    page = browser.new_page(viewport={"width": 360, "height": 780})
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.set_default_timeout(2000)
    expect.set_options(timeout=1800)

    def serve(route):
        path = urlsplit(route.request.url).path
        if path == "/":
            route.fulfill(
                content_type="text/html", body="<meta charset=utf-8><style>body{font:14px sans-serif}</style>"
            )
        elif path.endswith(".js") and (WWW / path.lstrip("/")).resolve().is_relative_to(WWW):
            route.fulfill(content_type="text/javascript", path=WWW / path.lstrip("/"))
        else:
            route.abort()

    page.route("**/*", serve)
    page.goto("https://wizard.test/")
    page.evaluate(
        """async ([ids, strings]) => {
          await import('/components/sber-wizard.js');
          const wizard = document.createElement('sber-wizard');
          const channels = ids.map((entity_id,i)=>({entity_id, friendly_name:'Клавиша '+(i+1), domain:'light'}));
          const group = {device_id:'tuya', name:'Выключатель', manufacturer:'Tuya', model:'TS0013',
            primary:channels[0],primary_alternatives:[...channels.slice(1),
              {entity_id:'light.indicator', friendly_name:'Подсветка', manual_reason:'config'}],
            linked_native:[],linked_compatible:[],unsupported:[],accepted_roles:[]};
          window.added = [];
          wizard.hass = {
            language:'ru', states:{},
            localize:(key, args={})=>{
              const t = key.split('.').slice(2).reduce((d, part)=>d?.[part],strings);
              return typeof t==='string' ? t.replace(/[{](\\w+)[}]/g, (_,k)=>args[k]??k) : undefined;
            },
            callWS:async request=>{
              switch(request.type.split('/').pop()){
                case 'list_categories':return {categories:[{group:'a',id:'light',label:'Свет'}],groups:[{id:'a',label:'Управление'}]};
                case 'list_devices_for_category':return {devices:[group]};
                case 'add_ha_device':window.added.push(request);return {success:true};
                default:throw Error(request.type);
              }
            }
          };
          document.body.append(wizard);
          await wizard.show();
        }""",
        [CHANNELS, json.loads((COMPONENT / "translations/ru.json").read_text())],
    )
    yield page
    page.close()
    assert not errors


@pytest.fixture
def page(wizard):
    wizard.get_by_role("radio", name="Свет").click()
    wizard.locator(".dialog-footer .btn-primary").click()
    return wizard


def finish(page):
    """Complete the review and return the actual per-channel WS requests."""
    page.locator(".dialog-footer .btn-primary").click()
    page.locator(".dialog-footer .btn-success").click()
    return [req["primary_entity_id"] for req in page.evaluate("window.added")]


@pytest.mark.parametrize("query", [CHANNELS[2], "кЛаВиШа 3"])
def test_search_selects_the_matching_output(page, query):
    """Matching the third output must never silently select the first."""
    page.get_by_role("searchbox").fill(query)
    expect(page.locator(".device-card")).to_have_count(1)
    page.locator(".device-card-header").click()
    assert finish(page) == [CHANNELS[2]]


@pytest.mark.parametrize("method", ["label", "keyboard", "checkbox"])
def test_event_does_not_reset_previous_selection(page, method):
    """Bubbling clicks and keydown events used to reset selection on the parent."""
    page.locator(".device-card-header").click()
    for name in ("Клавиша 2", "Клавиша 3"):
        control = page.get_by_role("checkbox", name=name)
        if method == "keyboard":
            control.press("Space")
        elif method == "label":
            page.get_by_text(name, exact=True).click()
        else:
            control.click()
    assert finish(page) == CHANNELS


def test_select_all_excludes_manual_options_and_clear_prevents_submit(page):
    """Changing channel selection never opts into hidden settings implicitly."""
    page.locator(".device-card-header").click()
    expect(page.get_by_text("Подсветка", exact=True)).to_have_count(0)
    page.get_by_role("button", name="Снять выбор").click()
    expect(page.locator(".dialog-footer .btn-primary")).to_be_disabled()
    page.get_by_role("button", name="Выбрать все каналы").click()
    expect(page.locator(".primary-option input:checked")).to_have_count(3)
    assert page.evaluate(
        "document.querySelector('sber-wizard').shadowRoot.querySelector('.body').scrollWidth <= document.querySelector('sber-wizard').shadowRoot.querySelector('.body').clientWidth"
    )
    assert finish(page) == CHANNELS


def test_extra_channel_requires_a_deliberate_choice(page):
    """An explicit manual override remains possible for a service control."""
    page.get_by_role("checkbox", name="Показать служебные и скрытые").check()
    page.get_by_role("searchbox").fill("Подсветка")
    page.locator(".device-card-header").click()
    expect(page.locator(".dialog-footer .btn-primary")).to_be_disabled()
    page.get_by_role("checkbox", name="Подсветка").check()
    assert finish(page) == ["light.indicator"]


def test_hidden_choices_never_submit_and_all_only_checks_real_channels(page):
    """Revealing settings should not add them in a batch."""
    show = page.get_by_role("checkbox", name="Показать служебные и скрытые")
    show.check()
    page.get_by_role("button", name="Выключатель").press("Enter")
    page.get_by_role("button", name="Выбрать все каналы").click()
    extra = page.get_by_role("checkbox", name="Подсветка")
    expect(extra).not_to_be_checked()
    extra.check()
    show.uncheck()
    expect(extra).to_have_count(0)
    assert finish(page) == CHANNELS


@pytest.mark.parametrize("width", [320, 1024])
def test_channel_identity_and_edits_survive_navigation(page, width):
    """The review shows the actual MQTT ID, never a slug guessed from a name."""
    page.set_viewport_size({"width": width, "height": 740})
    page.get_by_role("button", name="Выключатель").click()
    page.get_by_role("checkbox", name="Клавиша 3").check()
    page.get_by_role("button", name="Далее").click()
    expect(page.locator(".primary-form-header code")).to_have_text([CHANNELS[0], CHANNELS[2]])
    expect(page.locator(".primary-form input[readonly]")).to_have_count(0)
    page.get_by_role("textbox", name="Имя").last.fill("Люстра")
    page.get_by_role("textbox", name="Комната").last.fill("Кухня")
    page.get_by_role("button", name="Назад").click()
    page.get_by_role("checkbox", name="Клавиша 1").uncheck()
    page.get_by_role("button", name="Далее").click()
    expect(page.locator(".primary-form-header code")).to_have_text(CHANNELS[2])
    assert page.locator(".body").evaluate("el => el.scrollWidth <= el.clientWidth")
    page.locator(".btn-success").click()
    assert page.evaluate("window.added.map(r => [r.primary_entity_id,r.name,r.room])") == [
        [CHANNELS[2], "Люстра", "Кухня"]
    ]


def test_filter_hides_selection_and_blocks_invisible_submission(page):
    """A search that hides the chosen device cannot submit it."""
    page.locator(".device-card-header").click()
    page.get_by_role("searchbox").fill("ниоткуда")
    expect(page.locator(".device-card")).to_have_count(0)
    expect(page.locator(".dialog-footer .btn-primary")).to_be_disabled()
    page.get_by_role("searchbox").fill("Клавиша 2")
    page.locator(".device-card-header").click()
    assert finish(page) == [CHANNELS[1]]


def test_showing_service_controls_never_reexports_existing_channels(page):
    """When regular channels are all in Sber, only a deliberate setting can be added."""
    page.evaluate("""() => {
      const wizard=document.querySelector('sber-wizard');
      const device=wizard._devices[0];
      const channels=[device.primary, ...device.primary_alternatives];
      wizard._devices=[{...device,primary:channels.pop(),
        primary_alternatives:channels.map(c=>({...c,already_exposed:true}))}];
    }""")
    expect(page.locator(".device-card-header")).to_be_disabled()
    show = page.get_by_role("checkbox", name="Показать служебные и скрытые")
    show.check()
    page.locator(".device-card-header").click()
    expect(page.locator(".primary-option")).to_have_count(1)
    page.get_by_role("checkbox", name="Подсветка").check()
    show.uncheck()
    expect(page.locator(".dialog-footer .btn-primary")).to_be_disabled()


@pytest.fixture
def selection(wizard):
    wizard.evaluate(
        """() => {
          const element = document.querySelector("sber-wizard");
          const original = element.hass.callWS;
          const channel = {area:"Кухня", area_id:"kitchen", device:"Двойное реле", category:"light",
             entity_labels:[], device_labels:["home"], area_labels:["floor"]};
          const channels = [
            {...channel, name:"Стол", entity_id:"light.desk", entity_labels:["home"], revision:"1".repeat(64)},
            {...channel, name:"Фартук", entity_id:"light.wall", revision:"2".repeat(64)},
            {...channel, name:"Индикатор", entity_id:"light.led", manual_reason:"config", revision:"3".repeat(64)},
            {...channel, name:"Влажность", category:"sensor_air", entity_id:"sensor.humidity", telemetry:true,
              area:"Ванная", area_id:"bath", area_labels:[], device_labels:[], revision:"4".repeat(64)},
          ];
          window.listCalls = 0;
          element.hass.callWS = async (msg) => {
            if (msg.type.endsWith("/list_selection")) {
              window.listCalls++;
              return {kept:43, labels:{home:"В Салют",floor:"Первый этаж"}, channels};
            }
            if (msg.type.endsWith("/add_selection")) {
              window.added.push(msg);
              if (window.stale) throw {code:"selection_changed"};
              return {added:Object.keys(msg.selection)};
            }
            return original(msg);
          };
          element.addEventListener("wizard-complete", e => window.completed = e.detail.added_entity_ids);
        }"""
    )
    return wizard


@pytest.mark.parametrize("width", [320, 980])
def test_label_sources_and_independent_confirmation(selection, width):
    page = selection
    page.set_viewport_size({"width": width, "height": 700})
    page.get_by_role("radio", name="Метки", exact=True).check()
    page.get_by_role("checkbox", name="В Салют").check()
    page.get_by_role("checkbox", name="Первый этаж").check()
    page.get_by_role("button", name="Далее").click()
    expect(page.get_by_role("checkbox", name="Стол")).to_have_count(1)
    expect(page.get_by_role("checkbox", name="Стол")).to_be_checked()
    page.get_by_role("checkbox", name="Фартук").uncheck()
    expect(page.get_by_text("Индикатор", exact=True)).not_to_be_visible()
    expect(page.get_by_text("Влажность", exact=True)).not_to_be_visible()
    assert (
        page.evaluate("document.querySelector('sber-wizard').shadowRoot.querySelector('.dialog').scrollWidth") <= width
    )
    page.get_by_role("button", name="Проверить (1)").click()
    expect(page.get_by_text("Фартук", exact=True)).not_to_be_visible()
    assert page.evaluate("window.added") == []
    page.get_by_role("button", name="Добавить (1)").click()
    expect(page.get_by_role("dialog")).not_to_be_visible()
    assert page.evaluate("window.added") == [
        {"type": "sber_mqtt_bridge/add_selection", "selection": {"light.desk": "1" * 64}}
    ]
    assert page.evaluate("window.completed") == ["light.desk"]


def test_entity_only_matching_and_area_override(selection):
    page = selection
    page.get_by_role("radio", name="Метки", exact=True).check()
    page.get_by_role("checkbox", name="Учитывать метки").uncheck()
    expect(page.get_by_text("Первый этаж")).not_to_be_visible()
    page.get_by_role("checkbox", name="В Салют").press("Space")
    page.get_by_role("button", name="Далее").click()
    expect(page.get_by_role("checkbox", name="Стол")).to_be_checked()
    expect(page.get_by_text("Фартук", exact=True)).not_to_be_visible()
    page.get_by_role("radio", name="Комнаты").check()
    page.get_by_role("checkbox", name="Ванная").check()
    page.get_by_role("button", name="Далее").click()
    expect(page.get_by_role("checkbox", name="Влажность")).to_be_checked()
    expect(page.get_by_text("Стол", exact=True)).not_to_be_visible()
    assert page.evaluate("window.listCalls") == 1
    assert page.evaluate("window.added") == []


def test_domain_search_manual_and_review(selection):
    page = selection
    page.get_by_role("radio", name="Тип HA", exact=True).check()
    page.get_by_role("searchbox").fill("освещ")
    page.get_by_role("checkbox", name="Освещение (light)").check()
    page.get_by_role("button", name="Далее").click()
    page.get_by_role("checkbox", name="Показать служебные").check()
    expect(page.get_by_role("checkbox", name="Индикатор")).not_to_be_checked()
    page.get_by_role("checkbox", name="Индикатор").check()
    page.get_by_role("checkbox", name="Показать служебные").uncheck()
    page.get_by_role("searchbox").fill("light.wall")
    expect(page.get_by_text("Стол", exact=True)).not_to_be_visible()
    page.get_by_role("button", name="Проверить (2)").click()
    expect(page.get_by_text("Стол", exact=True)).to_be_visible()
    expect(page.get_by_text("Фартук", exact=True)).to_be_visible()
    expect(page.get_by_text("Индикатор", exact=True)).not_to_be_visible()
    page.get_by_role("button", name="Назад").click()
    expect(page.get_by_role("checkbox", name="Стол")).to_be_checked()
    assert page.evaluate("window.added") == []


def test_all_requires_explicit_selection_and_stale_review_can_refresh(selection):
    page = selection
    page.get_by_role("radio", name="Все", exact=True).check()
    expect(page.get_by_role("button", name="Проверить (0)")).to_be_disabled()
    expect(page.get_by_text("Влажность", exact=True)).not_to_be_visible()
    page.get_by_role("searchbox").fill("Фартук")
    page.get_by_role("button", name="Выбрать основные").click()
    page.get_by_role("button", name="Проверить (1)").click()
    page.evaluate("window.stale = true")
    page.get_by_role("button", name="Добавить (1)").click()
    expect(page.get_by_role("alert")).to_contain_text("Данные в HA изменились")
    assert page.evaluate("window.completed") is None
    page.get_by_role("button", name="Обновить список").click()
    expect(page.get_by_role("button", name="Проверить (0)")).to_be_disabled()
    assert page.evaluate("window.listCalls") == 2
    assert page.evaluate("window.added.length") == 1


def test_switching_after_a_failed_load_does_not_leave_spinner(selection):
    page = selection
    page.evaluate(
        """() => {
            const hass = document.querySelector("sber-wizard").hass;
            const call = hass.callWS;
            hass.callWS = (req) => {
              hass.callWS = call;
              return Promise.reject({message:"Offline"});
            };
        }"""
    )
    page.get_by_role("radio", name="Метки", exact=True).check()
    expect(page.get_by_role("alert")).to_contain_text("Offline")
    page.get_by_role("radio", name="Комнаты").check()
    expect(page.get_by_role("checkbox", name="Ванная")).to_be_visible()


def test_confirming_locks_the_wizard_until_ha_replies(selection):
    page = selection
    page.evaluate(
        """() => {
            const hass = document.querySelector("sber-wizard").hass;
            const call = hass.callWS;
            hass.callWS = (req) => req.type.endsWith("/add_selection")
              ? new Promise(resolve => { window.complete = () => resolve(call(req)); }) : call(req);
        }"""
    )
    page.get_by_role("radio", name="Все", exact=True).check()
    page.get_by_role("checkbox", name="Стол").press("Space")
    page.get_by_role("button", name="Проверить (1)").click()
    page.get_by_role("button", name="Добавить (1)").click()
    page.keyboard.press("Escape")
    expect(page.get_by_role("radio", name="Комнаты")).to_be_disabled()
    expect(page.get_by_role("button", name="Закрыть мастер")).to_be_disabled()
    expect(page.get_by_role("button", name="Назад")).to_be_disabled()
    page.evaluate("window.complete()")
    expect(page.get_by_role("dialog")).not_to_be_visible()
    assert page.evaluate("window.added.length") == 1


def test_label_on_only_hidden_or_already_represented_relays_shows_reasons_without_selecting(selection):
    page = selection
    page.evaluate(
        """() => {
            const hass = document.querySelector("sber-wizard").hass;
            const call = hass.callWS;
            hass.callWS = async (msg) => {
              const data = await call(msg);
              data.channels = data.channels.slice(0, 2).map((row, i) => ({
                ...row, entity_id: "switch.relay_" + i, manual_reason: i ? "hidden" : "represented",
              }));
              return data;
            };
        }"""
    )
    page.get_by_role("radio", name="Метки", exact=True).check()
    page.get_by_role("checkbox", name="В Салют").check()
    page.get_by_role("button", name="Далее").click()
    expect(page.get_by_text("Этим выходом уже управляет другая сущность")).to_be_visible()
    expect(page.get_by_text("Скрыто в Home Assistant")).to_be_visible()
    expect(page.get_by_role("button", name="Выбрать основные")).to_be_disabled()
    expect(page.get_by_role("button", name="Проверить (0)")).to_be_disabled()
    page.get_by_role("checkbox", name="Фартук").press("Space")
    page.get_by_role("button", name="Проверить (1)").click()
    expect(page.get_by_text("Фартук", exact=True)).to_be_visible()
    expect(page.get_by_text("Стол", exact=True)).not_to_be_visible()
    assert page.evaluate("window.added") == []
