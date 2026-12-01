// Copyright 2016 The Prometheus Authors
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

package promhttp

import (
	"net/http"
	"net/http/httptest"
	"regexp"
	"testing"

	"github.com/prometheus/common/expfmt"

	"github.com/prometheus/client_golang/prometheus"
)

func TestHandlerOpenMetricsNegotiation(t *testing.T) {
	for _, tc := range []struct {
		name                string
		accept              string
		enableOpenMetrics   bool
		acceptedFormats     []expfmt.Format
		expectedContentType string
		expectedBodyPattern string
		expectedBody        string
	}{
		{
			name:                "OpenMetrics 2.0 explicit accept via AcceptedFormats",
			accept:              "application/openmetrics-text;version=2.0.0",
			acceptedFormats:     []expfmt.Format{expfmt.FmtOpenMetrics_2_0_0},
			expectedContentType: "application/openmetrics-text; version=2.0.0; charset=utf-8; escaping=underscores",
			expectedBodyPattern: `^# HELP http_requests_total Total number of HTTP requests\.
# TYPE http_requests_total counter
http_requests_total 10\.0 st@\d+(\.\d+)?
# EOF
$`,
		},
		{
			name:                "OpenMetrics 2.0 preferred by q-value over 1.0.0 via AcceptedFormats",
			accept:              "application/openmetrics-text;version=2.0.0;q=0.9, application/openmetrics-text;version=1.0.0;q=0.8",
			acceptedFormats:     []expfmt.Format{expfmt.FmtOpenMetrics_2_0_0, expfmt.FmtOpenMetrics_1_0_0},
			expectedContentType: "application/openmetrics-text; version=2.0.0; charset=utf-8; escaping=underscores",
			expectedBodyPattern: `^# HELP http_requests_total Total number of HTTP requests\.
# TYPE http_requests_total counter
http_requests_total 10\.0 st@\d+(\.\d+)?
# EOF
$`,
		},
		{
			name:                "OpenMetrics 1.0.0 preferred by q-value over 2.0.0 via AcceptedFormats",
			accept:              "application/openmetrics-text;version=1.0.0;q=0.9, application/openmetrics-text;version=2.0.0;q=0.8",
			acceptedFormats:     []expfmt.Format{expfmt.FmtOpenMetrics_2_0_0, expfmt.FmtOpenMetrics_1_0_0},
			expectedContentType: "application/openmetrics-text; version=1.0.0; charset=utf-8; escaping=underscores",
			expectedBody: `# HELP http_requests Total number of HTTP requests.
# TYPE http_requests counter
http_requests_total 10.0
# EOF
`,
		},
		{
			name:                "OpenMetrics 1.0.0 explicit accept with EnableOpenMetrics",
			accept:              "application/openmetrics-text;version=1.0.0",
			enableOpenMetrics:   true,
			expectedContentType: "application/openmetrics-text; version=1.0.0; charset=utf-8; escaping=underscores",
			expectedBody: `# HELP http_requests Total number of HTTP requests.
# TYPE http_requests counter
http_requests_total 10.0
# EOF
`,
		},
		{
			name:                "OpenMetrics 2.0 requested falls back to text when AcceptedFormats is unset",
			accept:              "application/openmetrics-text;version=2.0.0",
			enableOpenMetrics:   true,
			expectedContentType: "text/plain; version=0.0.4; charset=utf-8; escaping=underscores",
			expectedBody: `# HELP http_requests_total Total number of HTTP requests.
# TYPE http_requests_total counter
http_requests_total 10
`,
		},
		{
			name:                "OpenMetrics 2.0 requested but EnableOpenMetrics is false",
			accept:              "application/openmetrics-text;version=2.0.0",
			enableOpenMetrics:   false,
			expectedContentType: "text/plain; version=0.0.4; charset=utf-8; escaping=underscores",
			expectedBody: `# HELP http_requests_total Total number of HTTP requests.
# TYPE http_requests_total counter
http_requests_total 10
`,
		},
		{
			name:                "OpenMetrics 2.0 via AcceptedFormats with fallback to text",
			accept:              "text/plain",
			acceptedFormats:     []expfmt.Format{expfmt.FmtOpenMetrics_2_0_0, expfmt.FmtText},
			expectedContentType: "text/plain; version=0.0.4; charset=utf-8; escaping=underscores",
			expectedBody: `# HELP http_requests_total Total number of HTTP requests.
# TYPE http_requests_total counter
http_requests_total 10
`,
		},
		// Not upstream: a set list is the whole set of formats, also with
		// EnableOpenMetrics, a format outside it is never negotiated, and when
		// nothing in the Accept header matches, the list order decides.
		{
			name:                "AcceptedFormats overrides EnableOpenMetrics",
			accept:              "application/openmetrics-text;version=1.0.0",
			enableOpenMetrics:   true,
			acceptedFormats:     []expfmt.Format{expfmt.FmtText},
			expectedContentType: "text/plain; version=0.0.4; charset=utf-8; escaping=underscores",
			expectedBody: `# HELP http_requests_total Total number of HTTP requests.
# TYPE http_requests_total counter
http_requests_total 10
`,
		},
		{
			name:                "protobuf requested but only text accepted",
			accept:              "application/vnd.google.protobuf;proto=io.prometheus.client.MetricFamily;encoding=delimited",
			acceptedFormats:     []expfmt.Format{expfmt.FmtText},
			expectedContentType: "text/plain; version=0.0.4; charset=utf-8; escaping=underscores",
			expectedBody: `# HELP http_requests_total Total number of HTTP requests.
# TYPE http_requests_total counter
http_requests_total 10
`,
		},
		{
			name:                "unmatched Accept falls back to the first listed format",
			accept:              "application/json",
			acceptedFormats:     []expfmt.Format{expfmt.FmtOpenMetrics_2_0_0, expfmt.FmtOpenMetrics_1_0_0},
			expectedContentType: "application/openmetrics-text; version=2.0.0; charset=utf-8; escaping=underscores",
			expectedBodyPattern: `^# HELP http_requests_total Total number of HTTP requests\.
# TYPE http_requests_total counter
http_requests_total 10\.0 st@\d+(\.\d+)?
# EOF
$`,
		},
		{
			name:                "unmatched Accept falls back to the first listed format when it is 1.0.0",
			accept:              "application/json",
			acceptedFormats:     []expfmt.Format{expfmt.FmtOpenMetrics_1_0_0, expfmt.FmtOpenMetrics_2_0_0},
			expectedContentType: "application/openmetrics-text; version=1.0.0; charset=utf-8; escaping=underscores",
			expectedBody: `# HELP http_requests Total number of HTTP requests.
# TYPE http_requests counter
http_requests_total 10.0
# EOF
`,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			reg := prometheus.NewRegistry()
			counter := prometheus.NewCounter(prometheus.CounterOpts{
				Name: "http_requests_total",
				Help: "Total number of HTTP requests.",
			})
			reg.MustRegister(counter)
			counter.Add(10)

			handler := HandlerFor(reg, HandlerOpts{
				EnableOpenMetrics: tc.enableOpenMetrics,
				AcceptedFormats:   tc.acceptedFormats,
			})
			writer := httptest.NewRecorder()
			request, err := http.NewRequest(http.MethodGet, "/", nil)
			if err != nil {
				t.Fatalf("unexpected error creating request: %v", err)
			}
			request.Header.Add(acceptHeader, tc.accept)

			handler.ServeHTTP(writer, request)

			if got := writer.Header().Get(contentTypeHeader); got != tc.expectedContentType {
				t.Errorf("expected Content-Type %q, got %q", tc.expectedContentType, got)
			}

			if tc.expectedBodyPattern != "" {
				matched, err := regexp.MatchString(tc.expectedBodyPattern, writer.Body.String())
				if err != nil {
					t.Fatalf("invalid regexp pattern %q: %v", tc.expectedBodyPattern, err)
				}
				if !matched {
					t.Errorf("expected body matching pattern:\n%s\ngot:\n%s", tc.expectedBodyPattern, writer.Body.String())
				}
			} else if got := writer.Body.String(); got != tc.expectedBody {
				t.Errorf("expected body:\n%s\ngot:\n%s", tc.expectedBody, got)
			}
		})
	}
}
