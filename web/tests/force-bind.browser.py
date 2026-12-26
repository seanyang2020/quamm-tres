"""Run with Python Playwright and Chromium after installing web dependencies."""
from pathlib import Path
import re
import os

from playwright.sync_api import sync_playwright, expect

web = Path(__file__).resolve().parents[1]
app = (web / "src/App.vue").read_text()
helpers = (web / "src/wirelogAssociation.js").read_text()
start = app.index('<el-dialog v-model="wlAssocDlg.visible"')
dialog = app[start:app.index("</el-dialog>", start) + len("</el-dialog>")]
logic = app[app.index("const wlAssocDlg ="):app.index("async function submitWirelogAssociation")]
exports = re.findall(r"export function (\w+)", helpers)
# Mount the production dialog with its actual handlers. Stub the surrounding
# console and capture POSTs locally so this cannot change live wiring.
setup = """
const {reactive,ref,computed} = Vue
const {ElMessage,ElMessageBox} = ElementPlus
const me=ref({role:'admin'}), devicePage=ref(null), wlBindDlg={}
const devices=[{device_id:'dev',display_name:'Target',status:'available'}]
const loadDevices=()=>{}, loadComresResources=()=>{}, refreshVirtualBindings=()=>{}
const source={slot:7,node_id:'new',owner_type:'virtual',owner_device_id:'DBG-A',
              can_force_rebind:true,replace_required:true,revision:'src'}
window.posts=[]
async function api(path,req){
  if(req) return posts.push([path,JSON.parse(req.body)])
  return {items:[source,...[1,2,3].map(slot=>({slot,node_id:'old',bound_device_id:'dev',
    revision:'v'+slot,can_force_rebind:slot>1 && !window.blocked}))]}
}
""" + helpers.replace("export function", "function") + logic + """
window.openTarget=()=>openWirelogAssociation(devices[0])
window.openSource=()=>selectPortTarget(source)
return {wlAssocDlg,wlAssocRows,wlAssocNodes,forceSource,devices,replacement,replacementOptions,
 replacementRevision,forceAssociation,canManageWirelogAssociation,wlAssocAction,wlAssocBlocked,
 loadWirelogAssociation,clearAssociationFilters,changeAssociationFilters,""" + ",".join(exports) + "}"

with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_BIN"))
    page = browser.new_page(viewport={"width": 1360, "height": 940})
    page.set_default_timeout(4000)
    page.set_content('<div id="app"></div>')
    for script in ["vue/dist/vue.global.prod.js", "element-plus/dist/index.full.min.js"]:
        page.add_script_tag(path=web / "node_modules" / script)
    page.add_style_tag(path=web / "node_modules/element-plus/dist/index.css")
    page.evaluate("([template,src])=>Vue.createApp({template,setup:new Function(src)})"
                  ".use(ElementPlus).mount('#app') && true", [dialog, setup])
    page.evaluate("openSource()")
    page.get_by_role("combobox").first.click()
    page.get_by_text("Target · dev", exact=True).click()
    page.locator(".el-select__wrapper").filter(has_text="目标已满三路").click()
    expect(page.locator(".el-select-dropdown__item:visible")).to_have_count(2)
    page.get_by_text("old · 路2", exact=True).click()
    page.get_by_role("button", name="强制换绑", exact=True).click()
    page.locator(".el-message-box input").fill("checked")
    page.locator(".el-message-box input").press("Enter")
    page.get_by_role("button", name="确认强制换绑").click()
    page.wait_for_function("posts.length === 1")
    path, body = page.evaluate("posts[0]")
    assert path == "/api/wirelog/nodes/new/force-bind"
    assert body["replace"] == dict(node_id="old", slot=2, expected_revision="v2")
    page.evaluate("window.blocked=true; openTarget()")
    expect(page.get_by_text("当前无可替换端口")).to_be_visible()
    browser.close()
    print("Chromium replacement dialog passed")
