// Copyright The Prometheus Authors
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

package prometheus

import (
	"testing"
	"testing/synctest"
	"time"

	dto "github.com/prometheus/client_model/go"
)

func collectCount(c Collector) int {
	ch := make(chan Metric, 100)
	c.Collect(ch)
	close(ch)
	n := 0
	for range ch {
		n++
	}
	return n
}

func TestTTLCounterVec(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ttl := 100 * time.Millisecond
		vec := V2.NewCounterVec(CounterVecOpts{
			CounterOpts:    CounterOpts{Name: "test_ttl_counter", Help: "test"},
			VariableLabels: UnconstrainedLabels([]string{"code"}),
			TTL:            ttl,
		})

		vec.WithLabelValues("200").Add(1)
		vec.WithLabelValues("404").Add(1)

		if n := collectCount(vec); n != 2 {
			t.Fatalf("expected 2 metrics, got %d", n)
		}

		time.Sleep(ttl + 50*time.Millisecond)

		if n := collectCount(vec); n != 0 {
			t.Fatalf("expected 0 metrics after TTL, got %d", n)
		}

		cleaned := vec.CleanupExpired()
		if cleaned != 2 {
			t.Fatalf("expected 2 cleaned, got %d", cleaned)
		}
	})
}

func TestTTLGaugeVec(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ttl := 100 * time.Millisecond
		vec := V2.NewGaugeVec(GaugeVecOpts{
			GaugeOpts:      GaugeOpts{Name: "test_ttl_gauge", Help: "test"},
			VariableLabels: UnconstrainedLabels([]string{"method"}),
			TTL:            ttl,
		})

		vec.WithLabelValues("GET").Set(10)
		vec.WithLabelValues("POST").Set(20)

		if n := collectCount(vec); n != 2 {
			t.Fatalf("expected 2 metrics, got %d", n)
		}

		time.Sleep(ttl + 50*time.Millisecond)
		// Touch only one.
		vec.WithLabelValues("GET").Set(30)

		if n := collectCount(vec); n != 1 {
			t.Fatalf("expected 1 metric after partial TTL, got %d", n)
		}
		if got := metricValue(t, vec.WithLabelValues("GET")); got != 30 {
			t.Fatalf("expected surviving metric value 30, got %v", got)
		}

		cleaned := vec.CleanupExpired()
		if cleaned != 1 {
			t.Fatalf("expected 1 cleaned, got %d", cleaned)
		}
	})
}

func TestTTLHistogramVec(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ttl := 100 * time.Millisecond
		vec := V2.NewHistogramVec(HistogramVecOpts{
			HistogramOpts:  HistogramOpts{Name: "test_ttl_histo", Help: "test"},
			VariableLabels: UnconstrainedLabels([]string{"status"}),
			TTL:            ttl,
		})

		vec.WithLabelValues("ok").Observe(0.5)
		vec.WithLabelValues("err").Observe(1.5)

		if n := collectCount(vec); n != 2 {
			t.Fatalf("expected 2 metrics, got %d", n)
		}

		time.Sleep(ttl + 50*time.Millisecond)

		if n := collectCount(vec); n != 0 {
			t.Fatalf("expected 0 metrics after TTL, got %d", n)
		}
	})
}

func TestTTLCachedChildKeepsAlive(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ttl := 100 * time.Millisecond
		vec := V2.NewHistogramVec(HistogramVecOpts{
			HistogramOpts:  HistogramOpts{Name: "test_ttl_cached", Help: "test"},
			VariableLabels: UnconstrainedLabels([]string{"status"}),
			TTL:            ttl,
		})

		cached := vec.WithLabelValues("ok")
		cached.Observe(0.5)

		// Hot path: only Observe on the cached child (no WithLabelValues).
		for range 5 {
			time.Sleep(80 * time.Millisecond)
			cached.Observe(0.1)
		}

		if n := collectCount(vec); n != 1 {
			t.Fatalf("expected 1 metric still alive via cached Observe, got %d", n)
		}
	})
}

func TestTTLRefreshPreventsExpiration(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ttl := 150 * time.Millisecond
		vec := V2.NewCounterVec(CounterVecOpts{
			CounterOpts:    CounterOpts{Name: "test_ttl_refresh", Help: "test"},
			VariableLabels: UnconstrainedLabels([]string{"code"}),
			TTL:            ttl,
		})

		cached := vec.WithLabelValues("200")
		cached.Add(1)

		for range 5 {
			time.Sleep(80 * time.Millisecond)
			cached.Add(1)
		}

		if n := collectCount(vec); n != 1 {
			t.Fatalf("expected 1 metric still alive, got %d", n)
		}
	})
}

func TestTTLZeroAndNegativeDisableExpiration(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		desc := NewDesc("ttl_disabled", "help", []string{"l"}, nil)
		newMetric := func(lvs ...string) Metric {
			return MustNewConstMetric(desc, CounterValue, 1, lvs...)
		}
		for _, ttl := range []time.Duration{0, -time.Second} {
			mv := V2.NewMetricVec(MetricVecOpts{Desc: desc, NewMetric: newMetric, TTL: ttl})
			if _, err := mv.GetMetricWithLabelValues("a"); err != nil {
				t.Fatal(err)
			}
			reg := NewRegistry()
			reg.MustRegister(mv)

			time.Sleep(time.Hour)
			if n := mv.CleanupExpired(); n != 0 {
				t.Fatalf("TTL %v: expected 0 cleaned, got %d", ttl, n)
			}
			if n := reg.CleanupExpired(); n != 0 {
				t.Fatalf("TTL %v: expected registry cleanup to remove nothing, got %d", ttl, n)
			}
			if _, err := reg.Gather(); err != nil {
				t.Fatal(err)
			}
			if n := collectCount(mv); n != 1 {
				t.Fatalf("TTL %v: expected the metric to stay, got %d", ttl, n)
			}
		}

		reg := NewRegistry()
		withTTL := V2.NewCounterVec(CounterVecOpts{
			CounterOpts:    CounterOpts{Name: "with_ttl_counter", Help: "help"},
			VariableLabels: UnconstrainedLabels([]string{"l"}),
			TTL:            time.Minute,
		})
		reg.MustRegister(withTTL)
		withTTL.WithLabelValues("a").Inc()
		time.Sleep(time.Minute + time.Millisecond)
		if n := reg.CleanupExpired(); n != 1 {
			t.Fatalf("expected registry cleanup to remove 1 metric of a registered TTL vector, got %d", n)
		}

		withTTL.WithLabelValues("a").Inc()
		if !reg.Unregister(withTTL) {
			t.Fatal("could not unregister the TTL vector")
		}
		time.Sleep(time.Minute + time.Millisecond)
		if n := reg.CleanupExpired(); n != 0 {
			t.Fatalf("expected registry cleanup to skip an unregistered vector, got %d", n)
		}
		if n := withTTL.CleanupExpired(); n != 1 {
			t.Fatalf("expected the unregistered vector to keep its expired metric, got %d", n)
		}
	})
}

func TestTTLZeroMeansNoExpiration(t *testing.T) {
	vec := NewCounterVec(CounterOpts{
		Name: "test_no_ttl",
		Help: "test",
	}, []string{"code"})

	vec.WithLabelValues("200").Add(1)

	cleaned := vec.CleanupExpired()
	if cleaned != 0 {
		t.Fatalf("expected 0 cleaned with no TTL, got %d", cleaned)
	}

	if n := collectCount(vec); n != 1 {
		t.Fatalf("expected 1 metric, got %d", n)
	}
}

func TestTTLWithGetMetricWith(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ttl := 100 * time.Millisecond
		vec := V2.NewGaugeVec(GaugeVecOpts{
			GaugeOpts:      GaugeOpts{Name: "test_ttl_getmetricwith", Help: "test"},
			VariableLabels: UnconstrainedLabels([]string{"method"}),
			TTL:            ttl,
		})

		g, err := vec.GetMetricWith(Labels{"method": "GET"})
		if err != nil {
			t.Fatal(err)
		}
		g.Set(42)

		time.Sleep(ttl + 50*time.Millisecond)

		if n := collectCount(vec); n != 0 {
			t.Fatalf("expected 0 after TTL, got %d", n)
		}

		g, _ = vec.GetMetricWith(Labels{"method": "GET"})
		g.Set(99)

		if n := collectCount(vec); n != 1 {
			t.Fatalf("expected 1 after re-access, got %d", n)
		}
	})
}

func TestTTLRegistryGatherCleansExpired(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ttl := 80 * time.Millisecond
		reg := NewRegistry()
		vec := V2.NewCounterVec(CounterVecOpts{
			CounterOpts:    CounterOpts{Name: "ttl_reg_gather", Help: "test"},
			VariableLabels: UnconstrainedLabels([]string{"code"}),
			TTL:            ttl,
		})
		reg.MustRegister(vec)

		vec.WithLabelValues("200").Add(1)
		if n := collectCount(vec); n != 1 {
			t.Fatalf("expected 1 metric before sleep, got %d", n)
		}

		time.Sleep(ttl + 40*time.Millisecond)

		if _, err := reg.Gather(); err != nil {
			t.Fatal(err)
		}

		if n := collectCount(vec); n != 0 {
			t.Fatalf("expected 0 metrics after Gather cleanup, got %d", n)
		}
		if cleaned := vec.CleanupExpired(); cleaned != 0 {
			t.Fatalf("expected nothing left to clean, got %d", cleaned)
		}
	})
}

func TestTTLZeroKeepsPlainChildren(t *testing.T) {
	vec := NewCounterVec(CounterOpts{Name: "ttl_zero_wrap", Help: "test"}, []string{"code"})
	if c := vec.WithLabelValues("200"); !isPlainCounter(c) {
		t.Fatalf("TTL==0 child should be *counter, got %T", c)
	}
	v2vec := V2.NewCounterVec(CounterVecOpts{
		CounterOpts:    CounterOpts{Name: "ttl_zero_wrap_v2", Help: "test"},
		VariableLabels: UnconstrainedLabels([]string{"code"}),
	})
	if c := v2vec.WithLabelValues("200"); !isPlainCounter(c) {
		t.Fatalf("TTL==0 child should be *counter, got %T", c)
	}
	gvec := V2.NewGaugeVec(GaugeVecOpts{
		GaugeOpts:      GaugeOpts{Name: "ttl_zero_wrap_g", Help: "test"},
		VariableLabels: UnconstrainedLabels([]string{"code"}),
		TTL:            -time.Second,
	})
	if g := gvec.WithLabelValues("200"); !isType[*gauge](g) {
		t.Fatalf("TTL<0 child should be *gauge, got %T", g)
	}
	hvec := V2.NewHistogramVec(HistogramVecOpts{
		HistogramOpts:  HistogramOpts{Name: "ttl_zero_wrap_h", Help: "test"},
		VariableLabels: UnconstrainedLabels([]string{"code"}),
	})
	if h := hvec.WithLabelValues("200"); !isType[*histogram](h) {
		t.Fatalf("TTL==0 child should be *histogram, got %T", h)
	}
}

func isPlainCounter(c Counter) bool {
	return isType[*counter](c)
}

func isType[T any](v any) bool {
	_, ok := v.(T)
	return ok
}

func TestTTLCustomMetricVecPreservesMetric(t *testing.T) {
	desc := NewDesc("ttl_custom", "help", []string{"l"}, nil)
	child := &counter{}
	mv := V2.NewMetricVec(MetricVecOpts{
		Desc:      desc,
		NewMetric: func(_ ...string) Metric { return child },
		TTL:       time.Minute,
	})
	metric, err := mv.GetMetricWithLabelValues("x")
	if err != nil {
		t.Fatal(err)
	}
	if metric != child {
		t.Fatalf("expected original custom child, got %T", metric)
	}
}

func TestTTLOrphanedCachedHandleAfterCleanup(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ttl := 50 * time.Millisecond
		vec := V2.NewCounterVec(CounterVecOpts{
			CounterOpts:    CounterOpts{Name: "ttl_orphan", Help: "test"},
			VariableLabels: UnconstrainedLabels([]string{"code"}),
			TTL:            ttl,
		})

		cached := vec.WithLabelValues("200")
		cached.Add(1)

		time.Sleep(ttl + 20*time.Millisecond)
		if n := vec.CleanupExpired(); n != 1 {
			t.Fatalf("expected 1 cleaned, got %d", n)
		}

		// Cached handle is detached: updates are not exported.
		cached.Add(5)
		if n := collectCount(vec); n != 0 {
			t.Fatalf("expected 0 exported after orphan update, got %d", n)
		}

		// Re-lookup creates a fresh child.
		fresh := vec.WithLabelValues("200")
		if fresh == cached {
			t.Fatal("expected a new child metric after cleanup")
		}
		fresh.Add(1)
		if n := collectCount(vec); n != 1 {
			t.Fatalf("expected 1 after re-lookup, got %d", n)
		}
		if got := metricValue(t, fresh); got != 1 {
			t.Fatalf("expected fresh metric value 1, got %v", got)
		}
	})
}

func TestTTLWithCollisions(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		vec := V2.NewCounterVec(CounterVecOpts{
			CounterOpts:    CounterOpts{Name: "ttl_collision", Help: "test"},
			VariableLabels: UnconstrainedLabels([]string{"code"}),
			TTL:            50 * time.Millisecond,
		})
		vec.hashAdd = func(_ uint64, _ string) uint64 { return 1 }

		vec.WithLabelValues("old").Add(1)
		survivor := vec.WithLabelValues("survivor")
		survivor.Add(2)
		time.Sleep(30 * time.Millisecond)

		fresh := vec.WithLabelValues("survivor")
		if fresh != survivor {
			t.Fatal("lookup replaced the live surviving metric")
		}
		fresh.Add(3)
		time.Sleep(30 * time.Millisecond)

		if cleaned := vec.CleanupExpired(); cleaned != 1 {
			t.Fatalf("expected one collided metric to be cleaned, got %d", cleaned)
		}
		if got := metricValue(t, fresh); got != 5 {
			t.Fatalf("expected surviving metric value 5, got %v", got)
		}
		if got := collectCount(vec); got != 1 {
			t.Fatalf("expected one surviving collided metric, got %d", got)
		}

		// Verify expired lookup replacement (WithLabelValues and With) in a bucket with collisions.
		expLV := vec.WithLabelValues("exp_lv")
		expLV.Add(10)
		expMap := vec.With(Labels{"code": "exp_map"})
		expMap.Add(20)
		time.Sleep(30 * time.Millisecond)

		fresh.Add(1)
		time.Sleep(30 * time.Millisecond)

		replacedLV := vec.WithLabelValues("exp_lv")
		if replacedLV == expLV || metricValue(t, replacedLV) != 0 {
			t.Fatal("expected expired collided metric to be replaced by WithLabelValues")
		}
		replacedMap := vec.With(Labels{"code": "exp_map"})
		if replacedMap == expMap || metricValue(t, replacedMap) != 0 {
			t.Fatal("expected expired collided metric to be replaced by With")
		}
		if got := metricValue(t, fresh); got != 6 {
			t.Fatalf("expected surviving collided metric value 6, got %v", got)
		}

		time.Sleep(60 * time.Millisecond)
		if cleaned := vec.CleanupExpired(); cleaned != 3 {
			t.Fatalf("expected all 3 collided metrics cleaned, got %d", cleaned)
		}
		if got := collectCount(vec); got != 0 {
			t.Fatalf("expected no collided metric after cleaning, got %d", got)
		}
	})
}

func metricValue(t *testing.T, metric Metric) float64 {
	t.Helper()
	m := &dto.Metric{}
	if err := metric.Write(m); err != nil {
		t.Fatal(err)
	}
	if m.Gauge != nil {
		return m.GetGauge().GetValue()
	}
	return m.GetCounter().GetValue()
}

func TestTTLSummaryVec(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ttl := 100 * time.Millisecond
		vec := V2.NewSummaryVec(SummaryVecOpts{
			SummaryOpts:    SummaryOpts{Name: "test_ttl_summary", Help: "test"},
			VariableLabels: UnconstrainedLabels([]string{"code"}),
			TTL:            ttl,
		})

		cached := vec.WithLabelValues("ok")
		cached.Observe(0.5)

		for range 5 {
			time.Sleep(80 * time.Millisecond)
			cached.Observe(0.1)
		}
		if n := collectCount(vec); n != 1 {
			t.Fatalf("expected 1 metric via cached Observe, got %d", n)
		}

		time.Sleep(ttl + 50*time.Millisecond)
		if n := collectCount(vec); n != 0 {
			t.Fatalf("expected 0 after idle TTL, got %d", n)
		}
	})
}

// cleanupCallSpy tracks whether Gather invoked CleanupExpired.
type cleanupCallSpy struct {
	selfCollector
	desc  *Desc
	calls int
}

func (s *cleanupCallSpy) Desc() *Desc { return s.desc }

func (s *cleanupCallSpy) Write(out *dto.Metric) error {
	return populateMetric(GaugeValue, 0, nil, nil, out, nil)
}

func (s *cleanupCallSpy) CleanupExpired() int {
	s.calls++
	return 0
}

func TestTTLRegistryGatherCallsCleanup(t *testing.T) {
	reg := NewRegistry()

	direct := &cleanupCallSpy{desc: NewDesc("spy_direct", "help", nil, nil)}
	direct.init(direct)
	wrapped := &cleanupCallSpy{desc: NewDesc("spy_wrapped", "help", nil, nil)}
	wrapped.init(wrapped)

	reg.MustRegister(direct, WrapCollectorWith(Labels{"scope": "wrapped"}, wrapped))
	if _, err := reg.Gather(); err != nil {
		t.Fatal(err)
	}
	if direct.calls != 1 {
		t.Fatalf("Gather must CleanupExpired on direct collectors, got %d calls", direct.calls)
	}
	if wrapped.calls != 1 {
		t.Fatalf("Gather must CleanupExpired through wrapping collectors, got %d calls", wrapped.calls)
	}
}
