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

package prometheus

import (
	"fmt"
	"math"
	"slices"
	"sync"
	"testing"

	dto "github.com/prometheus/client_model/go"
)

// writeCostBuckets returns n increasing upper bounds, 1 to n.
func writeCostBuckets(n int) []float64 {
	b := make([]float64, n)
	for i := range b {
		b[i] = float64(i + 1)
	}
	return b
}

// writeCostHistogram returns a classic histogram with one observation in every
// bucket and one above the highest bound. It gets a copy of buckets, so the
// caller's slice keeps the expected bounds.
func writeCostHistogram(buckets []float64) Histogram {
	h := NewHistogram(HistogramOpts{
		Name:    "write_cost",
		Help:    "Histogram for the Write cost checks.",
		Buckets: slices.Clone(buckets),
	})
	for _, b := range buckets {
		h.Observe(b)
	}
	h.Observe(math.MaxFloat64)
	return h
}

// writeCostAllocs returns the average number of allocations of one Write call
// into a new metric, as the registry does on every scrape.
func writeCostAllocs(h Histogram) float64 {
	return testing.AllocsPerRun(200, func() {
		m := &dto.Metric{}
		if err := h.Write(m); err != nil {
			panic(err)
		}
	})
}

// checkWriteCostClassic checks a written classic histogram of writeCostHistogram
// after extra additional observations of the highest bound.
func checkWriteCostClassic(t *testing.T, m *dto.Metric, buckets []float64, extra int) {
	t.Helper()
	h := m.GetHistogram()
	if h == nil {
		t.Fatal("no histogram written")
	}
	n := len(buckets)
	if got, want := h.GetSampleCount(), uint64(n+1+extra); got != want {
		t.Errorf("got sample count %d, want %d", got, want)
	}
	if got := len(h.GetBucket()); got != n {
		t.Fatalf("got %d buckets, want %d", got, n)
	}
	for i, b := range h.GetBucket() {
		if b.UpperBound == nil || b.CumulativeCount == nil {
			t.Fatalf("bucket %d: upper bound or cumulative count missing", i)
		}
		if got, want := b.GetUpperBound(), buckets[i]; got != want {
			t.Errorf("bucket %d: got upper bound %v, want %v", i, got, want)
		}
		want := uint64(i + 1)
		if i == n-1 {
			want += uint64(extra)
		}
		if got := b.GetCumulativeCount(); got != want {
			t.Errorf("bucket %d: got cumulative count %d, want %d", i, got, want)
		}
	}
}

func TestHistogramWriteCost(t *testing.T) {
	t.Run("default buckets", func(t *testing.T) {
		h := writeCostHistogram(DefBuckets)
		if allocs := writeCostAllocs(h); allocs > 8 {
			t.Errorf("Write with %d buckets: got %v allocations, want at most 8", len(DefBuckets), allocs)
		}
		m := &dto.Metric{}
		if err := h.Write(m); err != nil {
			t.Fatal(err)
		}
		checkWriteCostClassic(t, m, DefBuckets, 0)
	})

	t.Run("allocations do not grow with the bucket count", func(t *testing.T) {
		one := writeCostAllocs(writeCostHistogram(writeCostBuckets(1)))
		for _, n := range []int{3, 30, 200} {
			got := writeCostAllocs(writeCostHistogram(writeCostBuckets(n)))
			if got > one+2 {
				t.Errorf("Write with %d buckets: got %v allocations, with 1 bucket %v", n, got, one)
			}
		}
	})

	t.Run("written metrics do not share values", func(t *testing.T) {
		buckets := writeCostBuckets(5)
		h := writeCostHistogram(buckets)
		first := &dto.Metric{}
		if err := h.Write(first); err != nil {
			t.Fatal(err)
		}
		h.Observe(5)
		h.Observe(5)
		second := &dto.Metric{}
		if err := h.Write(second); err != nil {
			t.Fatal(err)
		}
		checkWriteCostClassic(t, first, buckets, 0)
		checkWriteCostClassic(t, second, buckets, 2)

		for _, b := range first.GetHistogram().GetBucket() {
			*b.UpperBound = -1
			*b.CumulativeCount = 1 << 40
		}
		checkWriteCostClassic(t, second, buckets, 2)

		third := &dto.Metric{}
		if err := h.Write(third); err != nil {
			t.Fatal(err)
		}
		checkWriteCostClassic(t, third, buckets, 2)
		h.Observe(0.5)
		fourth := &dto.Metric{}
		if err := h.Write(fourth); err != nil {
			t.Fatal(err)
		}
		if got := fourth.GetHistogram().GetBucket()[0].GetCumulativeCount(); got != 2 {
			t.Errorf("after an observation of 0.5: got cumulative count %d in the first bucket, want 2", got)
		}
		checkWriteCostClassic(t, third, buckets, 2)
	})

	t.Run("exemplars and the +Inf bucket", func(t *testing.T) {
		h := NewHistogram(HistogramOpts{
			Name:    "write_cost_exemplars",
			Help:    "Histogram for the Write cost checks.",
			Buckets: []float64{1, 2, 3},
		}).(*histogram)
		h.ObserveWithExemplar(0.5, Labels{"id": "a"})
		h.Observe(2.5)
		h.ObserveWithExemplar(7, Labels{"id": "b"})
		m := &dto.Metric{}
		if err := h.Write(m); err != nil {
			t.Fatal(err)
		}
		got := m.GetHistogram().GetBucket()
		want := []struct {
			bound    float64
			count    uint64
			exemplar string
		}{{1, 1, "a"}, {2, 1, ""}, {3, 2, ""}, {math.Inf(1), 3, "b"}}
		if len(got) != len(want) {
			t.Fatalf("got %d buckets, want %d", len(got), len(want))
		}
		for i, w := range want {
			b := got[i]
			if b.GetUpperBound() != w.bound || b.GetCumulativeCount() != w.count {
				t.Errorf("bucket %d: got bound %v count %d, want bound %v count %d", i, b.GetUpperBound(), b.GetCumulativeCount(), w.bound, w.count)
			}
			var id string
			if e := b.GetExemplar(); e != nil && len(e.GetLabel()) == 1 {
				id = e.GetLabel()[0].GetValue()
			}
			if id != w.exemplar {
				t.Errorf("bucket %d: got exemplar %q, want %q", i, id, w.exemplar)
			}
		}
	})

	t.Run("concurrent writes", func(t *testing.T) {
		buckets := writeCostBuckets(20)
		h := writeCostHistogram(buckets)
		const writers, rounds = 4, 200
		var wg sync.WaitGroup
		errs := make(chan error, writers)
		for w := range writers {
			wg.Add(1)
			go func() {
				defer wg.Done()
				for r := range rounds {
					h.Observe(float64(w + 1))
					m := &dto.Metric{}
					if err := h.Write(m); err != nil {
						errs <- err
						return
					}
					var prev uint64
					for i, b := range m.GetHistogram().GetBucket() {
						if b.GetUpperBound() != buckets[i] || b.GetCumulativeCount() < prev {
							errs <- fmt.Errorf("writer %d round %d: inconsistent bucket %d: bound %v, count %d after %d", w, r, i, b.GetUpperBound(), b.GetCumulativeCount(), prev)
							return
						}
						prev = b.GetCumulativeCount()
					}
					if prev > m.GetHistogram().GetSampleCount() {
						errs <- fmt.Errorf("writer %d round %d: cumulative count %d above sample count %d", w, r, prev, m.GetHistogram().GetSampleCount())
						return
					}
				}
			}()
		}
		wg.Wait()
		close(errs)
		for err := range errs {
			t.Error(err)
		}
		m := &dto.Metric{}
		if err := h.Write(m); err != nil {
			t.Fatal(err)
		}
		if got, want := m.GetHistogram().GetSampleCount(), uint64(len(buckets)+1+writers*rounds); got != want {
			t.Errorf("got sample count %d, want %d", got, want)
		}
	})
}
