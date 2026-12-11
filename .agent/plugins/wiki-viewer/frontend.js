/* wiki-viewer —— dock 📖 按钮：新页签打开独立 wiki 阅读页 /wiki。
 * 阅读页本体是 src/static/wiki.html（server.py @app.get("/wiki") 提供），
 * 数据路由由本插件 backend.py 注册（POST /api/wiki/tree、/api/wiki/page）。 */
(function () {
  AgtPlugin.ui.addButton({
    icon: '📖', label: 'Wiki 文档', background: '#1d4ed8',
    onClick: () => { window.open('/wiki', '_blank'); },
  });
  console.info('[wiki-viewer] 前端已装配（按钮1）');
})();
