// Copyright 2026 The Prometheus Authors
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

package testutil

import (
	"bytes"
	"errors"
	"io"
	"strings"
	"testing"

	dto "github.com/prometheus/client_model/go"
	"github.com/prometheus/common/expfmt"

	"github.com/prometheus/client_golang/prometheus"
)

func TestGatherAndFormat(t *testing.T) {
	const expected = `# HELP foo_bar A value that represents the number of bars in foo.
# TYPE foo_bar counter
foo_bar{fizz="bang"} 1
`
	reg := prometheus.NewPedanticRegistry()
	want := prometheus.NewCounterVec(
		prometheus.CounterOpts{
			Name: "foo_bar",
			Help: "A value that represents the number of bars in foo.",
		},
		[]string{"fizz"},
	)
	other := prometheus.NewCounter(prometheus.CounterOpts{
		Name: "other_total",
		Help: "A metric that should be filtered out.",
	})
	if err := reg.Register(want); err != nil {
		t.Fatal(err)
	}
	if err := reg.Register(other); err != nil {
		t.Fatal(err)
	}
	want.WithLabelValues("bang").Inc()
	other.Inc()

	got, err := GatherAndFormat(reg, expfmt.TypeTextPlain, "foo_bar")
	if err != nil {
		t.Fatalf("unexpected error: %s", err.Error())
	}
	gotS := string(got)
	if gotS != expected {
		t.Errorf("unexpected metric output, got %q, expected %q", gotS, expected)
	}
	if strings.Contains(gotS, "other_total") {
		t.Errorf("filtered gather included unexpected metric: %q", gotS)
	}
}

func TestGatherAndFormatAnyGatherer(t *testing.T) {
	newCounter := func(t *testing.T, reg *prometheus.Registry, name string, value float64) {
		t.Helper()
		c := prometheus.NewCounter(prometheus.CounterOpts{Name: name, Help: "Help for " + name + "."})
		if err := reg.Register(c); err != nil {
			t.Fatal(err)
		}
		c.Add(value)
	}

	t.Run("several registries behind one gatherer", func(t *testing.T) {
		const expected = `# HELP alpha_total Help for alpha_total.
# TYPE alpha_total counter
alpha_total 3
# HELP gamma_total Help for gamma_total.
# TYPE gamma_total counter
gamma_total 7
`
		first, second := prometheus.NewRegistry(), prometheus.NewRegistry()
		newCounter(t, first, "alpha_total", 3)
		newCounter(t, first, "beta_total", 5)
		newCounter(t, second, "gamma_total", 7)
		got, err := GatherAndFormat(prometheus.Gatherers{second, first}, expfmt.TypeTextPlain, "gamma_total", "alpha_total")
		if err != nil {
			t.Fatalf("unexpected error: %s", err)
		}
		if string(got) != expected {
			t.Errorf("unexpected metric output, got %q, expected %q", got, expected)
		}
	})

	t.Run("gatherer error is returned", func(t *testing.T) {
		errScrape := errors.New("upstream scrape exploded")
		g := prometheus.GathererFunc(func() ([]*dto.MetricFamily, error) {
			return nil, errScrape
		})
		_, err := GatherAndFormat(g, expfmt.TypeTextPlain, "alpha_total")
		if !errors.Is(err, errScrape) {
			t.Fatalf("expected an error wrapping %q, got %v", errScrape, err)
		}
	})

	t.Run("protobuf delimited output", func(t *testing.T) {
		reg := prometheus.NewRegistry()
		newCounter(t, reg, "alpha_total", 3)
		newCounter(t, reg, "beta_total", 5)
		got, err := GatherAndFormat(reg, expfmt.TypeProtoDelim, "beta_total")
		if err != nil {
			t.Fatalf("unexpected error: %s", err)
		}
		dec := expfmt.NewDecoder(bytes.NewReader(got), expfmt.NewFormat(expfmt.TypeProtoDelim))
		var names []string
		var value float64
		for {
			var mf dto.MetricFamily
			if err := dec.Decode(&mf); err != nil {
				if errors.Is(err, io.EOF) {
					break
				}
				t.Fatalf("output is not delimited protobuf: %s", err)
			}
			names = append(names, mf.GetName())
			if len(mf.GetMetric()) == 1 {
				value = mf.GetMetric()[0].GetCounter().GetValue()
			}
		}
		if len(names) != 1 || names[0] != "beta_total" || value != 5 {
			t.Errorf("decoded families %v with value %v, expected [beta_total] with value 5", names, value)
		}
	})

	t.Run("unknown name gives empty output", func(t *testing.T) {
		reg := prometheus.NewRegistry()
		newCounter(t, reg, "alpha_total", 3)
		got, err := GatherAndFormat(reg, expfmt.TypeTextPlain, "missing_total")
		if err != nil {
			t.Fatalf("unexpected error: %s", err)
		}
		if len(got) != 0 {
			t.Errorf("expected no output, got %q", got)
		}
	})
}
