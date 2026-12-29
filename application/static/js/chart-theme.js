/* Shared Chart.js 4 theme. Load after chartjs.min.js.
   Colors come from the --chart-* and --navy-* tokens in style.css. The series
   order is checked for color-blind separation: use it in order, don't shuffle. */
(function () {
  'use strict';
  var css = getComputedStyle(document.documentElement);
  function token(name) { return css.getPropertyValue(name).trim(); }

  var theme = window.ChartTheme = {
    token: token,
    primary: token('--bs-main-color-primary'),
    series: [1, 2, 3, 4, 5, 6].map(function (n) { return token('--chart-' + n); }),
    other: token('--chart-other')
  };

  var d = Chart.defaults;
  d.font.family = "'Inter', system-ui, sans-serif";
  d.font.size = 12;
  d.color = token('--color-text-muted');
  d.borderColor = token('--color-border');
  d.responsive = true;
  d.maintainAspectRatio = false;
  if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) d.animation = false;

  d.elements.bar.backgroundColor = theme.primary;
  d.elements.bar.hoverBackgroundColor = token('--navy-600');
  d.elements.bar.borderRadius = 4;
  d.datasets.bar.maxBarThickness = 24;
  d.elements.line.borderWidth = 2;
  d.elements.point.radius = 4;
  d.elements.arc.borderWidth = 2;
  d.elements.arc.borderColor = token('--color-surface');

  d.scale.grid.drawTicks = false;
  d.scale.border.display = false;
  d.scale.ticks.padding = 8;

  d.plugins.legend.position = 'bottom';
  d.plugins.legend.labels.boxWidth = 10;
  d.plugins.legend.labels.boxHeight = 10;
  Object.assign(d.plugins.tooltip, {
    backgroundColor: token('--navy-900'), padding: 10, cornerRadius: 6,
    boxWidth: 8, boxHeight: 8, boxPadding: 6, titleFont: { weight: '600' }
  });

  /* Value above each column, or at the end of each horizontal bar. */
  theme.valueLabels = {
    id: 'valueLabels',
    afterDatasetsDraw: function (chart) {
      var ctx = chart.ctx, horizontal = chart.options.indexAxis === 'y';
      ctx.save();
      ctx.fillStyle = token('--color-text');
      ctx.font = '600 11px ' + d.font.family;
      ctx.textAlign = horizontal ? 'left' : 'center';
      ctx.textBaseline = horizontal ? 'middle' : 'bottom';
      chart.data.datasets.forEach(function (set, i) {
        chart.getDatasetMeta(i).data.forEach(function (bar, j) {
          if (!set.data[j]) return;
          ctx.fillText(set.data[j], bar.x + (horizontal ? 6 : 0), bar.y - (horizontal ? 0 : 4));
        });
      });
      ctx.restore();
    }
  };

  /* Stacked bars for ordered levels, worst to best. sets: [{label, level: 1-4, data}].
     Opts: horizontal, unit, max. Each segment shows its value when there is room. */
  theme.levelBars = function (canvas, labels, sets, opts) {
    opts = opts || {};
    var unit = opts.unit || '';
    var valueAxis = { stacked: true, beginAtZero: true, max: opts.max, ticks: { precision: 0, callback: function (v) { return v + unit; } } };
    var nameAxis = { stacked: true, grid: { display: false } };
    var segmentLabels = {
      id: 'segmentLabels',
      afterDatasetsDraw: function (chart) {
        var ctx = chart.ctx;
        ctx.save();
        ctx.font = '600 11px ' + d.font.family;
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        sets.forEach(function (set, i) {
          if (!chart.isDatasetVisible(i)) return;
          ctx.fillStyle = set.level === 1 || set.level === 4 ? '#fff' : token('--color-text');
          chart.getDatasetMeta(i).data.forEach(function (bar, j) {
            var text = set.data[j] + unit, size = opts.horizontal ? bar.width : bar.height;
            if (!set.data[j] || size < (opts.horizontal ? ctx.measureText(text).width + 8 : 15)) return;
            var c = bar.getCenterPoint();
            ctx.fillText(text, c.x, c.y);
          });
        });
        ctx.restore();
      }
    };
    return new Chart(canvas, {
      type: 'bar',
      plugins: [segmentLabels],
      data: { labels: labels, datasets: sets.map(function (set) {
        var color = token('--level-' + set.level);
        return { label: set.label, data: set.data, backgroundColor: color, hoverBackgroundColor: color,
                 borderColor: token('--color-surface'), borderWidth: 1, borderSkipped: false, borderRadius: 2, maxBarThickness: 32 };
      }) },
      options: {
        indexAxis: opts.horizontal ? 'y' : 'x',
        plugins: { tooltip: { callbacks: { label: function (item) { return ' ' + item.dataset.label + ': ' + item.raw + unit; } } } },
        scales: opts.horizontal ? { x: valueAxis, y: nameAxis } : { x: nameAxis, y: valueAxis }
      }
    });
  };

  /* Charts described in the page by the columns() and doughnut() macros in includes/ui.html. */
  document.querySelectorAll('canvas[data-columns]').forEach(function (canvas) {
    var c = JSON.parse(canvas.dataset.columns);
    new Chart(canvas, {
      type: 'bar',
      plugins: [theme.valueLabels],
      data: { labels: c.labels, datasets: [{ label: c.unit, data: c.counts }] },
      options: {
        plugins: { legend: { display: false }, tooltip: { displayColors: false } },
        layout: { padding: { top: 18 } },
        scales: { y: { beginAtZero: true, ticks: { precision: 0 } }, x: { grid: { display: false } } }
      }
    });
  });
  document.querySelectorAll('canvas[data-doughnut]').forEach(function (canvas) {
    var rows = JSON.parse(canvas.dataset.doughnut), keys = JSON.parse(canvas.dataset.keys);
    new Chart(canvas, {
      type: 'doughnut',
      data: {
        labels: rows.map(function (r) { return r[0]; }),
        datasets: [{
          data: rows.map(function (r) { return r[1]; }),
          backgroundColor: rows.map(function (r) { return token(keys[r[0]] || '--chart-other'); })
        }]
      },
      options: { cutout: '64%', plugins: { legend: { display: false } } }
    });
  });

  // Canvas text is drawn once, so redraw when Inter finishes loading.
  if (document.fonts) {
    document.fonts.load("12px 'Inter'").then(function () {
      Object.values(Chart.instances).forEach(function (chart) { chart.update('none'); });
    });
  }

  /* Prints [data-print-root] on one landscape Letter page: charts become
     images, then the page is scaled to fit. Pages too long to stay readable that
     way are fitted to the width only and run on to more sheets. */
  window.printDashboard = function () {
    var body = document.querySelector('[data-print-root]');
    var swaps = [], decoded = [];
    document.querySelectorAll('.chart-wrap canvas').forEach(function (canvas) {
      var chart = Chart.getChart(canvas);
      if (chart) chart.update('none');
      var img = document.createElement('img');
      img.src = canvas.toDataURL('image/png');
      // Not .chart-wrap's stretch-to-fill rule: that would distort doughnuts and text.
      img.style.setProperty('object-fit', 'contain', 'important');
      canvas.insertAdjacentElement('afterend', img);
      canvas.style.display = 'none';
      swaps.push([canvas, img]);
      decoded.push(img.decode ? img.decode().catch(function () {}) : Promise.resolve());
    });
    var pageW = Math.round((279.4 - 8) / 25.4 * 96), pageH = Math.round((215.9 - 8) / 25.4 * 96);
    function applyZoom() {
      body.style.zoom = '1';
      // 3% spare: text can wrap a little differently once scaled, which would spill to page 2.
      var fitWidth = Math.min(pageW / body.scrollWidth, 1), fitPage = Math.min(fitWidth, pageH * 0.97 / body.scrollHeight);
      body.style.zoom = (fitPage < 0.5 ? fitWidth : fitPage).toFixed(4);
    }
    function cleanup() {
      body.style.zoom = '';
      swaps.forEach(function (s) { s[0].style.display = ''; s[1].remove(); });
      window.removeEventListener('beforeprint', applyZoom);
      window.removeEventListener('afterprint', cleanup);
    }
    window.addEventListener('beforeprint', applyZoom);
    window.addEventListener('afterprint', cleanup);
    Promise.all(decoded).then(function () { window.print(); });
  };
})();
