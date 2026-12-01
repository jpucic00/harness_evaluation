// Copyright 2014 The Prometheus Authors
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
// http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

// Hidden test of agenteval task g03-gather-duplicate-labels: TestGatherRejectsDuplicateLabelNames
// from prometheus/client_golang#2179, plus authored cases (a name repeated three
// times, unique labels out of order, a registered Collector) and a check that Gather
// leaves the label pairs it was given unchanged.

package prometheus_test

import (
	"strings"
	"testing"

	"github.com/prometheus/client_golang/prometheus"

	dto "github.com/prometheus/client_model/go"
)

type labelSnapshot struct {
	pair        *dto.LabelPair
	name, value string
}

func snapshotLabels(labels []*dto.LabelPair) []labelSnapshot {
	snap := make([]labelSnapshot, len(labels))
	for i, lp := range labels {
		snap[i] = labelSnapshot{pair: lp, name: lp.GetName(), value: lp.GetValue()}
	}
	return snap
}

func checkLabelsUnchanged(t *testing.T, labels []*dto.LabelPair, snap []labelSnapshot) {
	t.Helper()
	for i, lp := range labels {
		if lp != snap[i].pair || lp.GetName() != snap[i].name || lp.GetValue() != snap[i].value {
			t.Fatalf("Gather modified the label pairs it was given: position %d is now %s=%q, was %s=%q",
				i, lp.GetName(), lp.GetValue(), snap[i].name, snap[i].value)
		}
	}
}

// labelPairsMetric is a Metric whose Write returns a fixed, possibly invalid, set of
// label pairs, shared between calls.
type labelPairsMetric struct {
	desc   *prometheus.Desc
	labels []*dto.LabelPair
}

func (m labelPairsMetric) Desc() *prometheus.Desc { return m.desc }

func (m labelPairsMetric) Write(out *dto.Metric) error {
	out.Label = m.labels
	out.Counter = &dto.Counter{Value: new(2.7)}
	return nil
}

func (m labelPairsMetric) Describe(ch chan<- *prometheus.Desc) { ch <- m.desc }

func (m labelPairsMetric) Collect(ch chan<- prometheus.Metric) { ch <- m }

// Duplicated label names must be rejected no matter in which order the label
// pairs appear. Every other label check is independent of that order, and a
// metric family with duplicated labels results in invalid exposition.
func TestGatherRejectsDuplicateLabelNames(t *testing.T) {
	t.Parallel()

	for _, tc := range []struct {
		name      string
		labels    []*dto.LabelPair
		collector bool   // gather through a Registry with a registered Collector
		wantDup   string // the duplicated name; "" means Gather must succeed
	}{
		{
			name: "duplicates are adjacent",
			labels: []*dto.LabelPair{
				{Name: new("foo"), Value: new("bar")},
				{Name: new("foo"), Value: new("baz")},
			},
			wantDup: "foo",
		},
		{
			name: "duplicates are not adjacent",
			labels: []*dto.LabelPair{
				{Name: new("foo"), Value: new("bar")},
				{Name: new("interloper"), Value: new("value")},
				{Name: new("foo"), Value: new("baz")},
			},
			wantDup: "foo",
		},
		{
			name: "name repeated three times",
			labels: []*dto.LabelPair{
				{Name: new("zone"), Value: new("a")},
				{Name: new("app"), Value: new("web")},
				{Name: new("zone"), Value: new("b")},
				{Name: new("method"), Value: new("get")},
				{Name: new("zone"), Value: new("c")},
			},
			wantDup: "zone",
		},
		{
			name: "unique labels out of order",
			labels: []*dto.LabelPair{
				{Name: new("zone"), Value: new("a")},
				{Name: new("app"), Value: new("web")},
				{Name: new("method"), Value: new("get")},
			},
		},
		{
			name: "collector with duplicates not adjacent",
			labels: []*dto.LabelPair{
				{Name: new("foo"), Value: new("bar")},
				{Name: new("interloper"), Value: new("value")},
				{Name: new("foo"), Value: new("baz")},
			},
			collector: true,
			wantDup:   "foo",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()

			snap := snapshotLabels(tc.labels)
			var gatherer prometheus.Gatherer
			if tc.collector {
				reg := prometheus.NewRegistry()
				reg.MustRegister(labelPairsMetric{
					desc:   prometheus.NewDesc("broken_metric", "The registry should detect the duplicate label.", nil, nil),
					labels: tc.labels,
				})
				gatherer = reg
			} else {
				gatherer = prometheus.Gatherers{prometheus.GathererFunc(func() ([]*dto.MetricFamily, error) {
					return []*dto.MetricFamily{{
						Name: new("broken_metric"),
						Help: new("The registry should detect the duplicate label."),
						Type: dto.MetricType_COUNTER.Enum(),
						Metric: []*dto.Metric{{
							Label:   tc.labels,
							Counter: &dto.Counter{Value: new(2.7)},
						}},
					}}, nil
				})}
			}

			mfs, err := gatherer.Gather()
			checkLabelsUnchanged(t, tc.labels, snap)
			if tc.wantDup == "" {
				if err != nil {
					t.Fatalf("unexpected error: %v", err)
				}
				if len(mfs) != 1 || len(mfs[0].GetMetric()) != 1 {
					t.Fatalf("want one metric family with one metric, got %v", mfs)
				}
				var names []string
				for _, lp := range mfs[0].GetMetric()[0].GetLabel() {
					names = append(names, lp.GetName())
				}
				if got := strings.Join(names, ","); got != "app,method,zone" {
					t.Fatalf("gathered labels %s, want them sorted by name", got)
				}
				return
			}
			if err == nil {
				t.Fatal("expected an error for the duplicated label name, got none")
			}
			if want := `has two or more labels with the same name: ` + tc.wantDup; !strings.Contains(err.Error(), want) {
				t.Fatalf("unexpected error, want it to contain %q: %v", want, err)
			}
		})
	}
}
