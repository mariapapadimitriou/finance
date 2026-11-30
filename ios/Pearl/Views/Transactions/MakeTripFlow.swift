import SwiftUI
import UIKit

// Make a trip by its dates (product owner, 2026-11-29: Pearl no longer
// detects trips; only she makes them). Pearl redesign canvas › Pearl ›
// TR-Make (THL-122, THL-123, THL-226, THL-263):
//
// TR-40  The entry: + on Trips (AllTripsPage), and Make a trip on the
//        Calendar's Trips card (TripsCard)
// TR-41  When was the trip? From and To on one sheet, the range on the month
// TR-42  The purchases in those dates, ticked; the name; the live total
// TR-43  Made: Trips shows it, with a toast and Undo (AllTripsPage)
//
// Select › Make a trip (TR-07, TR-08) stays as it was.

/// The sheet's item (a sheet takes an item, not a flag).
struct MakingTrip: Identifiable {
    let id = UUID()
}

/// GET /api/trips/range: the rows between the dates, each with whether it's
/// usually not a trip and why, and the name to start from.
struct TripRange: Decodable {
    let start: String
    let end: String
    let name: String
    let rows: [Row]

    struct Row: Identifiable {
        let t: Transaction
        /// TR-42 "Usually not a trip": shown unticked.
        let off: Bool
        /// "Bills", "Income", "Card payment", "Transfer", "Savings".
        let reason: String?
        let currency: String
        var id: String { t.id }
    }

    private enum Keys: String, CodingKey { case start, end, name, rows }
    private struct Extra: Decodable {
        let id: String
        let suggestOff: Bool?
        let offReason: String?
        let currency: String?

        enum CodingKeys: String, CodingKey {
            case id, currency
            case suggestOff = "suggest_off"
            case offReason = "off_reason"
        }
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: Keys.self)
        start = try c.decode(String.self, forKey: .start)
        end = try c.decode(String.self, forKey: .end)
        name = (try? c.decode(String.self, forKey: .name)) ?? "Trip"
        let txns = (try? c.decodeIfPresent([Lenient<Transaction>].self, forKey: .rows))?.compactMap { $0.value } ?? []
        let extras = (try? c.decodeIfPresent([Lenient<Extra>].self, forKey: .rows))?.compactMap { $0.value } ?? []
        let by = Dictionary(extras.map { ($0.id, $0) }, uniquingKeysWith: { a, _ in a })
        rows = txns.map { t in
            let e = by[t.id]
            return Row(t: t, off: e?.suggestOff ?? false, reason: e?.offReason, currency: e?.currency ?? "CAD")
        }
    }
}

/// TR-41 then TR-42 on one Pearl sheet: the dates, then the purchases and
/// the name. "Dates" on TR-42 goes back with the dates kept; ✕ or a swipe
/// down leaves without a trip. `onMade` gets the new trip (TR-43).
struct MakeTripSheet: View {
    @EnvironmentObject private var app: AppModel
    let onClose: () -> Void
    let onMade: (Trip) -> Void

    private enum Stage { case dates, purchases }
    private enum End { case from, to }

    @State private var stage = Stage.dates
    @State private var from: Date?
    @State private var to: Date?
    @State private var editing = End.from
    @State private var month: Date
    @State private var forward = true
    @State private var loading = false
    @State private var range: TripRange?
    /// The rows she unticked, or the "usually not" ones she left off.
    @State private var off: Set<String> = []
    @State private var name = ""
    @State private var suggested = ""
    @State private var showAll = false
    @State private var busy = false
    @State private var error: String?

    private let cal = Calendar.current
    /// TR-42: the first few in the trip, then "16 more".
    private static let first = 5

    init(onClose: @escaping () -> Void, onMade: @escaping (Trip) -> Void) {
        self.onClose = onClose
        self.onMade = onMade
        let cal = Calendar.current
        let now = Date()
        _month = State(initialValue: cal.date(from: cal.dateComponents([.year, .month], from: now)) ?? now)
    }

    var body: some View {
        switch stage {
        case .dates: dates
        case .purchases: purchases
        }
    }

    // MARK: TR-41

    private var dates: some View {
        PearlSheet(dismissDisabled: loading) {
            APSheetTitle(title: "When was the trip?", close: onClose)
            HStack(spacing: 10) {
                field("From", from, .from)
                field("To", to ?? (editing == .to ? nil : from), .to)
            }
            PearlMonthGrid(month: month, selected: from ?? .distantPast, range: .pastOnly, forward: forward,
                           bump: false, pick: pick, step: step, span: span)
            if let error = error { APErrorLine(text: error) }
        } footer: {
            PearlSheetButtons(primary: "Show purchases", busy: loading, busyLabel: "Loading…") {
                Task { await show() }
            }
            .disabled(from == nil)
            .opacity(from == nil ? 0.45 : 1)
        }
    }

    /// The From and To wells; the one a day tap sets is focused.
    private func field(_ label: String, _ day: Date?, _ end: End) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(label).font(Nacre.footnote).foregroundColor(Pearl.muted).padding(.horizontal, 4)
            Button { editing = end } label: {
                Group {
                    if let day = day {
                        Text(PearlDateText.readout(day)).foregroundColor(Pearl.ink)
                    } else {
                        Text("Pick a day").foregroundColor(Pearl.muted)
                    }
                }
                .font(Nacre.body).lineLimit(1).minimumScaleFactor(0.8)
                .padding(.horizontal, 14)
                .frame(maxWidth: .infinity, minHeight: 44, alignment: .leading)
                .wellStyle(focused: editing == end)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel("\(label), \(day.map(PearlDateText.spoken) ?? "not picked")")
            .accessibilityAddTraits(editing == end ? .isSelected : [])
            .accessibilityIdentifier("make-trip-\(end == .from ? "from" : "to")")
        }
        .frame(maxWidth: .infinity)
    }

    private var span: ClosedRange<Date>? {
        guard let a = from else { return nil }
        let b = to ?? a
        return min(a, b)...max(a, b)
    }

    /// A day sets the focused end. From moves the focus to To; a To before
    /// From becomes the new From.
    private func pick(_ day: Date) {
        let d = cal.startOfDay(for: day)
        UISelectionFeedbackGenerator().selectionChanged()
        error = nil
        if editing == .from || from == nil {
            from = d
            if let t = to, t < d { to = nil }
            editing = .to
        } else if let f = from, d < f {
            from = d
        } else {
            to = d
        }
    }

    private func step(_ by: Int) {
        guard let m = cal.date(byAdding: .month, value: by, to: month) else { return }
        forward = by > 0
        withAnimation(UIAccessibility.isReduceMotionEnabled ? .easeInOut(duration: 0.2)
                      : .spring(response: 0.3, dampingFraction: 0.9)) { month = m }
    }

    private func show() async {
        guard let span = span else { return }
        loading = true
        defer { loading = false }
        do {
            let got: TripRange = try await app.api.get("api/trips/range",
                                                      query: ["start": Format.isoDay(span.lowerBound),
                                                              "end": Format.isoDay(span.upperBound)])
            // The same dates again keep what she ticked and typed.
            if range?.start != got.start || range?.end != got.end {
                off = Set(got.rows.filter(\.off).map(\.id))
                if name.isEmpty || name == suggested { name = got.name }
                suggested = got.name
                showAll = false
            }
            range = got
            error = nil
            stage = .purchases
        } catch {
            self.error = app.handle(error)
        }
    }

    // MARK: TR-42

    private var inTrip: [TripRange.Row] { range?.rows.filter { !$0.off } ?? [] }
    private var usuallyNot: [TripRange.Row] { range?.rows.filter(\.off) ?? [] }
    private var ticked: [TripRange.Row] { range?.rows.filter { !off.contains($0.id) } ?? [] }
    private var typed: String { name.trimmingCharacters(in: .whitespacesAndNewlines) }

    private var purchases: some View {
        VStack(spacing: 0) {
            header
            ScrollView {
                VStack(alignment: .leading, spacing: 0) {
                    Text("Name").font(Nacre.footnote).foregroundColor(Pearl.muted).padding(.horizontal, 4)
                        .padding(.bottom, 6)
                    PearlField(placeholder: "Name the trip", text: $name, identifier: "make-trip-name")
                        .accessibilityLabel("Name")
                    if let range = range, range.rows.isEmpty {
                        Text("Nothing between these dates.")
                            .font(Nacre.body).foregroundColor(Pearl.muted)
                            .frame(maxWidth: .infinity).padding(.top, 32)
                    }
                    if !inTrip.isEmpty {
                        APSectionLabel(text: "In the trip \u{00B7} \(inTrip.count)").padding(.top, 18).padding(.bottom, 8)
                        APCard {
                            let shown = showAll ? inTrip : Array(inTrip.prefix(Self.first))
                            ForEach(Array(shown.enumerated()), id: \.element.id) { i, r in
                                if i > 0 { APSeparator() }
                                row(r)
                            }
                            if !showAll && inTrip.count > Self.first {
                                APSeparator()
                                Button { withAnimation { showAll = true } } label: {
                                    Text("\(inTrip.count - Self.first) more")
                                        .font(.custom("Figtree-Regular", size: 15, relativeTo: .subheadline))
                                        .foregroundColor(Pearl.link)
                                        .padding(.horizontal, 16)
                                        .frame(maxWidth: .infinity, minHeight: 48, alignment: .leading)
                                        .contentShape(Rectangle())
                                }
                                .buttonStyle(.plain)
                                .accessibilityIdentifier("make-trip-more")
                            }
                        }
                    }
                    if !usuallyNot.isEmpty {
                        APSectionLabel(text: "Usually not a trip").padding(.top, 18).padding(.bottom, 8)
                        APCard {
                            ForEach(Array(usuallyNot.enumerated()), id: \.element.id) { i, r in
                                if i > 0 { APSeparator() }
                                row(r)
                            }
                        }
                    }
                }
                .padding(.horizontal, 16).padding(.top, 12).padding(.bottom, 24)
            }
            .scrollDismissesKeyboard(.interactively)
            foot
        }
        .background(SheetBackground())
        .presentationDetents([.large])
        .presentationDragIndicator(.visible)
        .interactiveDismissDisabled(busy)
        .modifier(MakeTripPaper())
        // "Trip" selected, ready to type over: a tap on the name selects
        // Pearl's suggestion whole, so her first letter replaces it.
        .onReceive(NotificationCenter.default.publisher(for: UITextField.textDidBeginEditingNotification)) { n in
            guard let f = n.object as? UITextField, f.text == suggested else { return }
            DispatchQueue.main.async { f.selectAll(nil) }
        }
    }

    /// `.shead`: Dates on the left (back to TR-41), "Mar 4–9", the glass ✕.
    private var header: some View {
        ZStack {
            Text(range.map { Format.span($0.start, $0.end) } ?? "")
                .font(Nacre.headline).foregroundColor(Pearl.ink)
                .padding(.horizontal, 72)
                .accessibilityLabel(range.map { Format.spokenSpan($0.start, $0.end) } ?? "")
                .accessibilityAddTraits(.isHeader)
            HStack {
                Button { error = nil; stage = .dates } label: {
                    Text("Dates").font(.custom("Figtree-Medium", size: 17, relativeTo: .body))
                        .foregroundColor(Pearl.link)
                        .frame(minWidth: 44, minHeight: 44).contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityHint("Goes back to the dates")
                .accessibilityIdentifier("make-trip-dates")
                Spacer()
                APGlassButton(action: onClose)
            }
        }
        .frame(minHeight: 44)
        .padding(.horizontal, 16).padding(.top, 20).padding(.bottom, 4)
    }

    /// `.prow`: the name over "Mar 4 · Lodging", the amount in its colour,
    /// the tick. One tap anywhere on the row toggles it.
    private func row(_ r: TripRange.Row) -> some View {
        let on = !off.contains(r.id)
        return Button {
            UISelectionFeedbackGenerator().selectionChanged()
            if on { off.insert(r.id) } else { off.remove(r.id) }
        } label: {
            HStack(spacing: 12) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(r.t.merchant).font(Nacre.body).foregroundColor(Pearl.ink).lineLimit(1)
                    Text(sub(r)).font(Nacre.subheadline).foregroundColor(Pearl.muted).lineLimit(1)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                Text(money(r)).font(Nacre.headline).monospacedDigit()
                    .foregroundColor(r.t.rowTone)
                    .lineLimit(1).fixedSize()
                    .padding(.trailing, 12)
                APTickBox(on: on)
            }
            .padding(.horizontal, 16).padding(.vertical, 10)
            .frame(minHeight: 60)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(r.t.merchant), \(Format.monthDay(r.t.date)), \(Format.spoken(money(r)))")
        .accessibilityAddTraits(on ? [.isButton, .isSelected] : .isButton)
        .accessibilityIdentifier("make-trip-row")
    }

    /// "Mar 4 · Lodging"; "Mar 8 · ⇄ Card payment".
    private func sub(_ r: TripRange.Row) -> String {
        let what: String
        if r.t.cardPayment || r.reason == "Card payment" {
            what = "\u{21C4} Card payment"
        } else {
            what = r.reason ?? r.t.label
        }
        return "\(Format.short(r.t.date)) \u{00B7} \(what)"
    }

    /// "−$142.00", and its currency only when it isn't the one most rows
    /// are billed in (TR-02m).
    private func money(_ r: TripRange.Row) -> String {
        Format.row(r.t) + (r.currency == mainCurrency ? "" : " \(r.currency)")
    }

    private var mainCurrency: String {
        let counts = Dictionary(grouping: range?.rows ?? [], by: \.currency).mapValues(\.count)
        return counts.max { $0.value < $1.value }?.key ?? "CAD"
    }

    /// The live count and total over Make trip (`.trip-foot`).
    private var foot: some View {
        VStack(spacing: 10) {
            HStack(alignment: .firstTextBaseline) {
                Text("\(ticked.count) purchase\(ticked.count == 1 ? "" : "s")")
                    .font(.custom("Figtree-Regular", size: 15, relativeTo: .subheadline))
                    .foregroundColor(Pearl.muted)
                Spacer(minLength: 8)
                Text(total)
                    .font(.custom("Fraunces-SemiBold", size: 22, relativeTo: .title2))
                    .monospacedDigit()
                    .foregroundColor(Pearl.moneyOut)
                    .lineLimit(1).minimumScaleFactor(0.6)
                    .accessibilityIdentifier("make-trip-total")
            }
            .padding(.horizontal, 4)
            .accessibilityElement(children: .combine)
            if let error = error { APErrorLine(text: error) }
            Button("Make trip") { Task { await make() } }
                .buttonStyle(PearlPrimaryButtonStyle(busy: busy, busyLabel: "Making…"))
                .disabled(busy || ticked.isEmpty || typed.isEmpty)
                .opacity(ticked.isEmpty || typed.isEmpty ? 0.45 : 1)
                .accessibilityIdentifier("make-trip-go")
        }
        .padding(.horizontal, 16).padding(.top, 12).padding(.bottom, 12)
        .background(alignment: .top) { APSeparator() }
    }

    /// Per billing currency, as a trip's total is (TR-02m): spending adds,
    /// money back takes off. No minus: a trip's total is a total.
    private var total: String {
        var by: [String: Double] = [:]
        for r in ticked {
            by[r.currency, default: 0] += r.t.inflow ? -r.t.amount : r.t.amount
        }
        let parts = by.map { (currency: $0.key, amount: abs($0.value)) }.sorted { $0.amount > $1.amount }
        return Format.totals(parts)
    }

    private func make() async {
        guard !busy, !typed.isEmpty, !ticked.isEmpty else { return }
        busy = true
        defer { busy = false }
        do {
            let reply: TripReply = try await app.api.post("api/trips", ["ids": ticked.map(\.id), "name": typed,
                                                                        "by": "her"])
            guard let trip = reply.trip else { return }
            error = nil
            onMade(trip)
        } catch {
            self.error = app.handle(error)
        }
    }
}

/// The full sheet's own surface and corners where iOS lets us say so.
private struct MakeTripPaper: ViewModifier {
    func body(content: Content) -> some View {
        if #available(iOS 16.4, *) {
            content.presentationBackground { SheetBackground() }
                .presentationCornerRadius(38)
        } else {
            content
        }
    }
}
