import {format, node} from './common.js';

function svgNode(tag, text, attributes = {}) {
  const element = document.createElementNS('http://www.w3.org/2000/svg', tag);
  if (text !== undefined) element.textContent = text;
  for (const [key, value] of Object.entries(attributes)) element.setAttribute(key, value);
  return element;
}

export function trafficChart(result, containerWidth) {
  const total = result.totals;
  const chartWidth = Math.max(320, Math.round(containerWidth)), right = chartWidth - 20;
  const svg = svgNode('svg', undefined, {viewBox: '0 0 ' + chartWidth + ' 230', role: 'img', 'data-ui': 'request-histogram',
    'aria-label': total.requests + ' finished requests grouped by ' + result.interval + '; ' + total.errors + ' failed and ' + total.cancelled + ' cancelled.'});
  const maximum = Math.max(4, Math.ceil(Math.max(...result.buckets.map(bucket => bucket.requests)) / 4) * 4);
  const width = (right - 50) / result.buckets.length;
  for (let tick = 0; tick <= 4; tick++) {
    const y = 190 - tick * 40;
    svg.append(svgNode('line', undefined, {x1: 50, x2: right, y1: y, y2: y, 'data-ui': 'histogram-grid'}),
      svgNode('text', format(maximum * tick / 4), {x: 42, y: y + 4, 'text-anchor': 'end', 'data-ui': 'histogram-label'}));
  }
  result.buckets.forEach((bucket, index) => {
    const x = 50 + index * width, group = svgNode('g');
    group.append(svgNode('title', bucket.start + ' – ' + bucket.end + ': ' + bucket.requests + ' requests, '
      + bucket.errors + ' failed, ' + bucket.cancelled + ' cancelled' + (!bucket.observed ? ' (before observation)' : bucket.partial ? ' (partial bucket)' : '')));
    let y = 190;
    for (const [kind, count] of [['completed', bucket.requests - bucket.errors - bucket.cancelled], ['failed', bucket.errors], ['cancelled', bucket.cancelled]]) {
      const height = count / maximum * 160;
      y -= height;
      if (count) group.append(svgNode('rect', undefined, {x, y, width: Math.max(.5, width - .5), height,
        'data-ui': 'histogram-' + kind + (bucket.partial ? ' histogram-partial' : '')}));
    }
    group.append(svgNode('rect', undefined, {x, y: 30, width, height: 160, 'data-ui': 'histogram-hit'}));
    svg.append(group);
    if (index === 0 || index === Math.floor(result.buckets.length / 2) || index === result.buckets.length - 1) {
      const label = result.interval === 'day' ? bucket.start.slice(0, 10)
        : result.interval === 'hour' ? bucket.start.slice(5, 16).replace('T', ' ') : bucket.start.slice(11, 16);
      svg.append(svgNode('text', label, {x: index === result.buckets.length - 1 ? right : x, y: 216,
        'text-anchor': index === 0 ? 'start' : index === result.buckets.length - 1 ? 'end' : 'middle', 'data-ui': 'histogram-label'}));
    }
  });
  return svg;
}

export function trafficLegend() {
  const legend = node('p', undefined, {'data-ui': 'histogram-legend'});
  for (const [kind, label] of [['completed', 'completed'], ['failed', 'failed'], ['cancelled', 'cancelled / disconnected']]) {
    legend.append(node('span', label, {'data-ui': 'legend-' + kind}));
  }
  return legend;
}
