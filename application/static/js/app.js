/* App shell: sidebar groups, icon-only mode, mobile drawer, filter reset.
   Preferences are kept in localStorage; failures there are ignored. */
(function () {
  'use strict';
  var root = document.documentElement;
  var sidebar = document.getElementById('sidenav-main');
  var wide = window.matchMedia('(min-width: 1200px)');

  function save(key, value) { try { localStorage.setItem(key, value); } catch (e) { /* private mode */ } }

  if (sidebar) {
    var toggles = Array.prototype.slice.call(sidebar.querySelectorAll('.side-toggle'));
    var isMini = function () { return wide.matches && root.classList.contains('sidebar-mini'); };

    var closeFlyouts = function () {
      sidebar.querySelectorAll('.side-group.flyout').forEach(function (group) {
        group.classList.remove('flyout');
        group.querySelector('.side-toggle').setAttribute('aria-expanded', 'false');
      });
    };
    // Outside icon-only mode, aria-expanded always mirrors whether the list is shown.
    var syncGroups = function () {
      closeFlyouts();
      toggles.forEach(function (btn) {
        var list = document.getElementById(btn.getAttribute('aria-controls'));
        btn.setAttribute('aria-expanded', String(!isMini() && !list.hidden));
      });
    };

    toggles.forEach(function (btn) {
      var group = btn.closest('.side-group');
      var list = document.getElementById(btn.getAttribute('aria-controls'));
      btn.addEventListener('click', function () {
        if (isMini()) {
          var open = !group.classList.contains('flyout');
          closeFlyouts();
          if (!open) return;
          list.hidden = false;
          group.classList.add('flyout');
          btn.setAttribute('aria-expanded', 'true');
          var top = Math.min(btn.getBoundingClientRect().top, window.innerHeight - list.offsetHeight - 16);
          group.style.setProperty('--flyout-top', Math.max(8, top) + 'px');
          return;
        }
        list.hidden = !list.hidden;
        btn.setAttribute('aria-expanded', String(!list.hidden));
        var state = {};
        toggles.forEach(function (t) {
          state[t.dataset.group] = !document.getElementById(t.getAttribute('aria-controls')).hidden;
        });
        save('sidebar-groups', JSON.stringify(state));
      });
    });

    var miniBtn = document.getElementById('sidebarMiniToggle');
    var syncMini = function () {
      var mini = root.classList.contains('sidebar-mini');
      miniBtn.setAttribute('aria-label', mini ? 'Expand sidebar' : 'Collapse sidebar');
      miniBtn.title = miniBtn.getAttribute('aria-label');
      miniBtn.setAttribute('aria-expanded', String(!mini));
      syncGroups();
    };
    miniBtn.addEventListener('click', function () {
      save('sidebar-mini', root.classList.toggle('sidebar-mini') ? '1' : '0');
      syncMini();
    });
    syncMini();

    var menuBtn = document.getElementById('iconNavbarSidenav');
    var setDrawer = function (open) {
      root.classList.toggle('sidebar-open', open);
      menuBtn.setAttribute('aria-expanded', String(open));
      menuBtn.setAttribute('aria-label', open ? 'Close navigation menu' : 'Open navigation menu');
      if (open) sidebar.querySelector('a').focus();
    };
    menuBtn.addEventListener('click', function () { setDrawer(!root.classList.contains('sidebar-open')); });
    document.querySelector('.app-backdrop').addEventListener('click', function () { setDrawer(false); });
    // Keep keyboard focus inside the open drawer.
    sidebar.addEventListener('focusout', function (e) {
      if (root.classList.contains('sidebar-open') && e.relatedTarget && !sidebar.contains(e.relatedTarget)) {
        sidebar.querySelector('a').focus();
      }
    });
    wide.addEventListener('change', function () { setDrawer(false); syncGroups(); });

    document.addEventListener('click', function (e) { if (!e.target.closest('.side-group')) closeFlyouts(); });
    document.addEventListener('keydown', function (e) {
      if (e.key !== 'Escape') return;
      var open = sidebar.querySelector('.side-group.flyout .side-toggle');
      closeFlyouts();
      if (open) open.focus();
      if (root.classList.contains('sidebar-open')) { setDrawer(false); menuBtn.focus(); }
    });
  }

  // Reset uses the same routes as the filters, one after another because each
  // response replaces the session cookie.
  var reset = document.getElementById('gf-reset');
  if (reset) {
    reset.addEventListener('click', function () {
      reset.disabled = true;
      reset.dataset.urls.split(' ').reduce(function (chain, url) {
        return chain.then(function () { return fetch(url, { redirect: 'manual', credentials: 'same-origin' }); });
      }, Promise.resolve()).then(function () { window.location.reload(); }, function () { reset.disabled = false; });
    });
  }

  // Rows with data-href open on click; the link inside them serves keyboard users.
  document.querySelectorAll('.data-table tr[data-href]').forEach(function (row) {
    row.addEventListener('click', function (e) {
      if (!e.target.closest('a, button, input') && !String(window.getSelection())) window.location = row.dataset.href;
    });
  });

  // Open the tab named in the address, such as /student/5#pane-interventions.
  var tabButton = /^#pane-[\w-]+$/.test(location.hash) && document.querySelector('[data-bs-target="' + location.hash + '"]');
  if (tabButton) bootstrap.Tab.getOrCreateInstance(tabButton).show();
})();
