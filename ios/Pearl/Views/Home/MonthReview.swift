import SwiftUI
import UIKit

// The monthly review (AI Phase 5, THL-311; Pearl redesign canvas, Home page,
// "Monthly review" A: MR-A1 MR-01 / MR-02, MR-A2 MR-03a–f, MR-A3 MR-04a–d;
// THL-125, THL-186, THL-81, THL-117). A card on Home from the 1st to the 7th
// (MR-01), one page (MR-02), and "<Month> in review" at the top of each
// closed month in Cash flow (MR-04d). The server computes every number and
// picks every row (finance/month_review.py); Claude's one line shows only
// when the server sends one. No notification and no dot anywhere.

// MARK: - What the server sends

/// GET /api/month-review: Home's card, or none.
struct MonthReviewCardReply: Decodable {
    var card: MonthReviewCard? = nil
}

struct MonthReviewCard: Decodable, Equatable {
    let month: String
    let name: String
    let nextName: String
    let under: Bool
    let by: Double
    var carry: Double? = nil

    enum CodingKeys: String, CodingKey {
        case month, name, under, by, carry
        case nextName = "next_name"
    }
}

/// GET /api/month-review/<month>: the page.
struct MonthReviewPage: Decodable {
    let month: String
    let name: String
    let nextName: String
    let firstMonth: Bool
    var since: String? = nil
    let cameIn: Double
    let spent: Double
    var saved: Double = 0
    let under: Bool
    let by: Double
    let share: Double
    var carry: Carry? = nil
    /// What the month before carried in (already in Into <next>):
    /// "Plus $10,746 over from October".
    var carriedIn: CarriedIn? = nil
    var changes: [Change] = []
    var worth: Worth? = nil
    var line: String? = nil
    var current = false

    struct Carry: Decodable {
        let amount: Double
        var opens = false
    }

    struct CarriedIn: Decodable {
        let amount: Double
        let from: String
    }

    struct Change: Decodable, Identifiable {
        let kind: String
        let id: String
        let title: String
        let line: String
        var tone: String? = nil
        var icon: String? = nil
        var target: WorthItem.Target? = nil
    }

    struct Worth: Decodable {
        let item: WorthItem
        let name: String
    }

    enum CodingKeys: String, CodingKey {
        case month, name, since, spent, saved, under, by, share, carry, changes, worth, line, current
        case nextName = "next_name"
        case firstMonth = "first_month"
        case cameIn = "came_in"
        case carriedIn = "carried_in"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        month = try c.decode(String.self, forKey: .month)
        name = try c.decode(String.self, forKey: .name)
        nextName = try c.decode(String.self, forKey: .nextName)
        firstMonth = (try? c.decode(Bool.self, forKey: .firstMonth)) ?? false
        since = try? c.decodeIfPresent(String.self, forKey: .since)
        cameIn = (try? c.decode(Double.self, forKey: .cameIn)) ?? 0
        spent = try c.decode(Double.self, forKey: .spent)
        saved = (try? c.decode(Double.self, forKey: .saved)) ?? 0
        carriedIn = try? c.decodeIfPresent(CarriedIn.self, forKey: .carriedIn)
        under = try c.decode(Bool.self, forKey: .under)
        by = try c.decode(Double.self, forKey: .by)
        share = (try? c.decode(Double.self, forKey: .share)) ?? 0
        carry = try? c.decodeIfPresent(Carry.self, forKey: .carry)
        changes = ((try? c.decodeIfPresent([Lenient<Change>].self, forKey: .changes)) ?? nil)?.compactMap(\.value) ?? []
        worth = try? c.decodeIfPresent(Worth.self, forKey: .worth)
        line = try? c.decodeIfPresent(String.self, forKey: .line)
        current = (try? c.decode(Bool.self, forKey: .current)) ?? false
    }
}

/// GET /api/month-review/months: each closed month with a review (MR-04d).
struct MonthReviewMonths: Decodable {
    struct Month: Decodable {
        let month: String
        let name: String
        let under: Bool
        let by: Double
    }
    var months: [Month] = []
}

private struct ReviewOK: Decodable {
    var ok: Bool? = nil
}

/// "$312 left over", "$460 over": the month on its own, Cash flow's card.
enum MonthReviewWords {
    static func result(under: Bool, by: Double) -> String {
        "\(Format.whole(by)) \(under ? "left over" : "over")"
    }

    /// "Plus $10,746 over from October", "Plus $200 left over from October".
    static func carriedIn(_ amount: Double, from month: String) -> String {
        "Plus \(Format.whole(amount)) \(amount < 0 ? "over" : "left over") from \(month)"
    }

    /// "+$339 carries into November", "−$113 taken off November".
    static func carry(_ amount: Double, into month: String) -> String {
        amount < 0 ? "−\(Format.whole(amount)) taken off \(month)" : "+\(Format.whole(amount)) carries into \(month)"
    }

    /// "November" for "2026-10", while the page loads.
    static func nextName(_ month: String) -> String {
        let parts = month.split(separator: "-").compactMap { Int($0) }
        guard parts.count == 2 else { return "next month" }
        let (y, m) = parts[1] == 12 ? (parts[0] + 1, 1) : (parts[0], parts[1] + 1)
        return Format.monthName(String(format: "%04d-%02d", y, m))
    }
}

// MARK: - MR-01 · the card on Home

/// review.css `.mr-card`: the pearl (40), "OCTOBER IN REVIEW", "$312 under
/// your Allowance" (Fraunces 22/600, the figure in money-in, or over-ink when
/// over), "+$339 carries into November" (15 muted), See your review (48).
/// ✕ is 44 pt with a 28 pt `chip` disc, top right.
struct MonthReviewCardView: View {
    let card: MonthReviewCard
    let open: () -> Void
    let close: () -> Void

    private var tone: Color { card.under ? Pearl.moneyIn : AllowanceZone.overInk }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(alignment: .top, spacing: 12) {
                PearlOrb(size: 40).padding(.top, 2)
                VStack(alignment: .leading, spacing: 0) {
                    Text("\(card.name) in review".uppercased())
                        .font(.custom("Figtree-SemiBold", size: 12, relativeTo: .caption)).tracking(1.2)
                        .foregroundColor(Pearl.muted)
                    (Text(Format.whole(card.by)).foregroundColor(tone)
                        + Text(" \(card.under ? "left over" : "over")").foregroundColor(Pearl.ink))
                        .font(.custom("Fraunces-SemiBold", size: 22, relativeTo: .title2))
                        .fixedSize(horizontal: false, vertical: true)
                        .padding(.top, 2)
                    if let carry = card.carry, abs(carry) >= 0.5 {
                        carryLine(carry).padding(.top, 2)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.trailing, 30)
                .accessibilityElement(children: .combine)
            }
            Button("See your review", action: open)
                .buttonStyle(PearlPrimaryButtonStyle(sortCard: true))
                .accessibilityIdentifier("month-review-open")
        }
        .padding(18)
        .apCard()
        .overlay(alignment: .topTrailing) {
            Button(action: close) {
                Image(systemName: "xmark").font(.system(size: 12, weight: .bold))
                    .foregroundColor(Pearl.muted)
                    .frame(width: 28, height: 28)
                    .background(Circle().fill(APlus.chip))
                    .frame(width: 44, height: 44)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .padding(4)
            .accessibilityLabel("Close the review card")
            .accessibilityIdentifier("month-review-close")
        }
    }

    private func carryLine(_ carry: Double) -> some View {
        let words = MonthReviewWords.carry(carry, into: card.nextName)
        let figure = String(words.prefix { $0 != " " })
        return (Text(figure).font(.custom("Figtree-SemiBold", size: 15, relativeTo: .subheadline))
                    .foregroundColor(carry < 0 ? AllowanceZone.overInk : Pearl.moneyIn)
                + Text(words.dropFirst(figure.count)))
            .font(.custom("Figtree-Regular", size: 15, relativeTo: .subheadline))
            .foregroundColor(Pearl.muted)
            .fixedSize(horizontal: false, vertical: true)
    }
}

// MARK: - MR-04d · Cash flow's row

/// "October in review · $312 left over", the small pearl (36)
/// and a chevron, on its own card at the top of its month.
struct MonthReviewRow: View {
    let month: MonthReviewMonths.Month
    let open: () -> Void

    var body: some View {
        Button(action: open) {
            HStack(spacing: 12) {
                PearlOrb(size: 36)
                VStack(alignment: .leading, spacing: 2) {
                    Text("\(month.name) in review").font(.custom("Figtree-Regular", size: 16, relativeTo: .body))
                        .foregroundColor(Pearl.ink)
                    Text(MonthReviewWords.result(under: month.under, by: month.by))
                        .font(Nacre.footnote).foregroundColor(Pearl.muted)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                APChevron()
            }
            .padding(.horizontal, 16).padding(.vertical, 12)
            .frame(minHeight: 64)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .apCard()
        .accessibilityElement(children: .combine)
        .accessibilityHint("Opens the review")
        .accessibilityIdentifier("month-review-row-\(month.month)")
    }
}

// MARK: - MR-02 · the page

/// "October · How your month went": How it went (the figure, "Spent $X of
/// $Y", the Allowance meter and Claude's line), Into November (From last
/// month, opening How it adds up), What changed (up to three rows, each
/// opening where it lives), Worth a look (one question) and Done. Loading
/// (MR-03e) and Couldn't load with Try again (MR-03f).
@MainActor
struct MonthReviewView: View {
    @EnvironmentObject private var app: AppModel
    @Environment(\.dismiss) private var dismiss
    let month: String
    /// Done (MR-04c): the card is gone when Home shows again.
    var onDone: () -> Void = {}
    /// A What changed row's category: Cash flow, filtered (CashFlowFocus).
    var openCategory: (WorthItem.Target) -> Void = { _ in }

    @State private var page: MonthReviewPage?
    @State private var failed = false
    @State private var answered: String?
    @State private var sheet: WorthItem?

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                OwedTitle(title: page?.name ?? Format.monthName(month))
                Text(page?.firstMonth == true ? "Your first month with Pearl" : "How your month went")
                    .font(.custom("Figtree-Medium", size: 14, relativeTo: .subheadline))
                    .foregroundColor(Pearl.muted)
                    .padding(.leading, 4).padding(.top, 4)
                if let page = page {
                    MonthReviewBody(page: page, answered: answered, actions: actions)
                } else if failed {
                    MonthReviewFailed { Task { await load() } }
                } else {
                    MonthReviewLoading(next: MonthReviewWords.nextName(month))
                }
            }
            .padding(.horizontal, Pearl.gutter).padding(.bottom, 32)
        }
        .nacreScreen()
        .apPushedPage { dismiss() }
        .task { if page == nil { await load() } }
        .sheet(item: $sheet) { item in
            if let s = item.sheet {
                WorthFactSheet(item: item, sheet: s,
                               onYes: { sheet = nil; Task { await answer(yes: true) } },
                               onNo: { sheet = nil; Task { await answer(yes: false) } },
                               close: { sheet = nil })
            }
        }
    }

    private var actions: MonthReviewActions {
        MonthReviewActions(
            open: { change in open(change) },
            yes: { Task { await answer(yes: true) } },
            no: { Task { await answer(yes: false) } },
            sheet: { sheet = $0 },
            done: { Task { await done() } })
    }

    private func load() async {
        failed = false
        do {
            let got: MonthReviewPage = try await app.api.get("api/month-review/\(month)")
            withAnimation(.easeInOut(duration: 0.2)) { page = got }
        } catch {
            if app.handle(error) != nil || (error as? APIError) == .offline { failed = true }
        }
    }

    /// "Each row only opens where that thing lives": a category in Cash
    /// flow (a bill opens Income and bills by its own link).
    private func open(_ change: MonthReviewPage.Change) {
        guard let target = change.target, target.screen == "category" else { return }
        openCategory(target)
    }

    /// MR-04b: Keep (or the item's own yes), or its second answer, answered
    /// in place with Worth a look's own call, so Home's item goes too. Undo
    /// on the toast puts the question back.
    private func answer(yes: Bool) async {
        guard let worth = page?.worth else { return }
        let item = worth.item
        let second = item.no != nil
        do {
            let reply: WorthReply = try await app.api.post("api/worth-a-look",
                                                          ["action": yes ? "yes" : second ? "no" : "not_now",
                                                           "id": item.id])
            UINotificationFeedbackGenerator().notificationOccurred(.success)
            withAnimation(.easeInOut(duration: 0.25)) { answered = Self.said(item, name: worth.name, yes: yes) }
            app.changed()
            guard yes || second else { return }
            let undoAction = yes ? "undo_yes" : "undo_no"
            let toast = yes && item.kind == "forgotten" ? "Pearl won’t ask about \(worth.name) again."
                : reply.toast ?? "Done"
            app.say(toast, undo: { [api = app.api, weak app] in
                let _: WorthReply = try await api.post("api/worth-a-look", ["action": undoAction, "id": item.id])
                await MainActor.run {
                    withAnimation(.easeInOut(duration: 0.25)) { answered = nil }
                    app?.changed()
                }
            })
        } catch {
            if let words = app.handle(error) { app.say(words) }
        }
    }

    /// The row once answered (MR-04b): "Crave: kept".
    static func said(_ item: WorthItem, name: String, yes: Bool) -> String {
        let who = name.isEmpty ? item.title : name
        switch (item.kind, yes) {
        case ("forgotten", true): return "\(who): kept"
        case ("forgotten", false): return "\(who): not yours anymore"
        case ("price_rise", true): return "\(who): updated"
        case ("price_rise", false): return "\(who): left as it was"
        case (_, true): return "\(who): added"
        default: return "\(who): not now"
        }
    }

    /// MR-04c: Done takes the card off Home and goes back.
    private func done() async {
        if page?.current == true {
            let _: ReviewOK? = try? await app.api.post("api/month-review/\(month)/dismiss", ["how": "done"])
            onDone()
        }
        dismiss()
    }
}

/// What the page's rows ask for.
struct MonthReviewActions {
    let open: (MonthReviewPage.Change) -> Void
    let yes: () -> Void
    let no: () -> Void
    let sheet: (WorthItem) -> Void
    let done: () -> Void
}

/// The page once it has come.
private struct MonthReviewBody: View {
    let page: MonthReviewPage
    let answered: String?
    let actions: MonthReviewActions

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            MonthReviewHero(page: page).padding(.top, 16)
            if let carry = page.carry {
                APSectionLabel(text: "Into \(page.nextName)").padding(.top, 24).padding(.bottom, 8)
                MonthReviewCarryRow(carry: carry, next: page.nextName)
            }
            if !page.changes.isEmpty {
                APSectionLabel(text: "What changed").padding(.top, 24).padding(.bottom, 8)
                APCard {
                    ForEach(Array(page.changes.enumerated()), id: \.element.id) { i, change in
                        if i > 0 { APSeparator(afterFace: false) }
                        MonthReviewChangeRow(change: change) { actions.open(change) }
                    }
                }
            }
            if let worth = page.worth {
                APSectionLabel(text: "Worth a look").padding(.top, 24).padding(.bottom, 8)
                APCard {
                    if let said = answered {
                        HStack(spacing: 12) {
                            APIcon.good("checkmark")
                            Text(said).font(.custom("Figtree-Regular", size: 16, relativeTo: .body))
                                .foregroundColor(Pearl.ink)
                                .frame(maxWidth: .infinity, alignment: .leading)
                        }
                        .padding(.horizontal, 16).padding(.vertical, 10).frame(minHeight: 56)
                        .accessibilityElement(children: .combine)
                        .accessibilityIdentifier("month-review-answered")
                        .transition(.opacity)
                    } else {
                        WorthRow(item: worth.item, onOpen: {}, onYes: actions.yes, onNotNow: actions.no,
                                 onGotIt: {}, onSheet: { actions.sheet(worth.item) }, showAmount: false)
                    }
                }
            }
            Button("Done", action: actions.done)
                .buttonStyle(PearlSecondaryButtonStyle())
                .padding(.top, 24)
                .accessibilityIdentifier("month-review-done")
        }
    }
}

/// review.css `.mr-hero` on the Fact card: "YOUR OCTOBER" (or "SINCE YOU
/// JOINED, OCT 12"), "$312 left over" (Fraunces 34, money-in; over in
/// over-ink, the only red), Cash flow's "Came in · Spent · Saved", "Plus
/// $X over from September" when the month before carried in, the meter, then
/// Claude's line under a hairline with the nacre dot (MR-03b: none, nothing
/// says so).
private struct MonthReviewHero: View {
    let page: MonthReviewPage

    /// "Came in $6,588 · Spent $5,888 · Saved $1,160" (no Saved when nothing was).
    private var summary: String {
        var parts = ["Came in \(Format.whole(page.cameIn))", "Spent \(Format.whole(page.spent))"]
        if page.saved >= 0.5 { parts.append("Saved \(Format.whole(page.saved))") }
        return parts.joined(separator: " · ")
    }

    private var over: String {
        if page.firstMonth, let since = page.since { return "Since you joined, \(Format.short(since))" }
        return "Your \(page.name)"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            VStack(alignment: .leading, spacing: 0) {
                AskStyle.over(over)
                Text(MonthReviewWords.result(under: page.under, by: page.by))
                    .font(AskStyle.big).monospacedDigit()
                    .foregroundColor(page.under ? Pearl.moneyIn : AllowanceZone.overInk)
                    .lineLimit(1).minimumScaleFactor(0.7)
                    .padding(.top, 2)
                // Cash flow's card, word for word (2026-12-05).
                Text(summary).font(Nacre.subheadline).foregroundColor(Pearl.muted)
                    .fixedSize(horizontal: false, vertical: true)
                if let c = page.carriedIn, abs(c.amount) >= 0.5 {
                    Text(MonthReviewWords.carriedIn(c.amount, from: c.from))
                        .font(Nacre.subheadline)
                        .foregroundColor(c.amount < 0 ? AllowanceZone.overInk : Pearl.moneyIn)
                        .fixedSize(horizontal: false, vertical: true)
                        .padding(.top, 2)
                        .accessibilityIdentifier("month-review-carried-in")
                }
            }
            .accessibilityElement(children: .combine)
            .accessibilityIdentifier("month-review-figure")
            ReviewMeter(share: page.share, over: !page.under)
                .padding(.top, 14).padding(.bottom, 2)
            if let line = page.line, !line.isEmpty {
                Rectangle().fill(APlus.separator).frame(height: 0.5).padding(.top, 14)
                    .accessibilityHidden(true)
                HStack(alignment: .top, spacing: 10) {
                    Circle().fill(APlus.nacreDot).frame(width: 8, height: 8).padding(.top, 6)
                        .accessibilityHidden(true)
                    Text(line).font(Nacre.subheadline).foregroundColor(Pearl.ink)
                        .fixedSize(horizontal: false, vertical: true)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .padding(.top, 12)
                .accessibilityIdentifier("month-review-line")
            }
        }
        .padding(.horizontal, 16).padding(.top, 16).padding(.bottom, 14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .apCard()
    }
}

/// The Cash flow month card's meter (`.cfm`) at the month's end: the three
/// zones' track, the fill to what she spent of the Allowance (seaglass to
/// lilac; over, on to rose at 70%) and the bead.
struct ReviewMeter: View {
    let share: Double
    let over: Bool

    var body: some View {
        GeometryReader { g in
            let w = g.size.width
            let fill = w * min(max(share, 0), 1)
            let colors = over ? [Color(hex: 0x8FE0D4), Color(hex: 0xC9A8FF), Color(hex: 0xF59AB8)]
                              : [Color(hex: 0x8FE0D4), Color(hex: 0xC9A8FF)]
            ZStack(alignment: .leading) {
                HStack(spacing: 3) {
                    ForEach(0..<3, id: \.self) { i in
                        RoundedRectangle(cornerRadius: 5, style: .continuous).fill(AllowanceZone.zones[i])
                            .frame(width: max((w - 6) * [80, 20, 15][i] / 115, 0), height: 10)
                    }
                }
                if fill > 0.5 {
                    RoundedRectangle(cornerRadius: 5, style: .continuous)
                        .fill(LinearGradient(stops: over
                                             ? [.init(color: colors[0], location: 0), .init(color: colors[1], location: 0.7),
                                                .init(color: colors[2], location: 1)]
                                             : [.init(color: colors[0], location: 0), .init(color: colors[1], location: 1)],
                                             startPoint: .leading, endPoint: .trailing))
                        .frame(width: fill, height: 10)
                }
                AllowanceBead(size: 18, glow: colors.last ?? .white, edge: 1.5, meter: true)
                    .offset(x: min(max(fill - 9, -4), w - 14))
            }
            .frame(width: w, height: 10)
        }
        .frame(height: 18)
        .accessibilityHidden(true)
    }
}

/// Into November: "From last month · Added to November · +$339" (or "Taken
/// off November · −$113" in over-ink), opening How it adds up (H-30) on the
/// review of last month.
private struct MonthReviewCarryRow: View {
    let carry: MonthReviewPage.Carry
    let next: String

    var body: some View {
        let lost = carry.amount < 0
        let line = HStack(spacing: 12) {
            if lost {
                APIcon(symbol: "arrow.right.to.line")
            } else {
                APIcon.good("arrow.right.to.line")
            }
            VStack(alignment: .leading, spacing: 2) {
                Text("From last month").font(.custom("Figtree-Regular", size: 16, relativeTo: .body))
                    .foregroundColor(Pearl.ink)
                Text(lost ? "Taken off \(next)" : "Added to \(next)")
                    .font(Nacre.footnote).foregroundColor(Pearl.muted).lineLimit(1)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            Text((lost ? "−" : "+") + Format.whole(carry.amount))
                .font(.custom("Figtree-SemiBold", size: 16, relativeTo: .body)).monospacedDigit()
                .foregroundColor(lost ? AllowanceZone.overInk : Pearl.moneyIn)
                .pearlAmountFit().fixedSize()
            if carry.opens { APChevron() }
        }
        .padding(.horizontal, 16).padding(.vertical, 12)
        .frame(minHeight: 64)
        .contentShape(Rectangle())
        return Group {
            if carry.opens {
                NavigationLink { AddsUpView() } label: { line }.buttonStyle(.plain)
                    .accessibilityHint("Opens How it adds up")
            } else {
                line
            }
        }
        .apCard()
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("month-review-carry")
    }
}

/// One What changed row: down in money-in's wash, up / a price rise / a new
/// subscription in the rose one; it opens where that thing lives.
private struct MonthReviewChangeRow: View {
    let change: MonthReviewPage.Change
    let open: () -> Void

    private var icon: APIcon {
        switch change.icon {
        case "down": return APIcon.good("arrow.down.right")
        case "price": return APIcon(symbol: "tag")
        case "subscription": return APIcon(symbol: "tv")
        default: return APIcon(symbol: "arrow.up.right")
        }
    }

    var body: some View {
        if change.target?.screen == "category" {
            Button(action: open) { row }.buttonStyle(.plain)
                .accessibilityIdentifier("month-review-change-\(change.id)")
        } else {
            // A bill: Income and bills.
            NavigationLink { IncomeBillsView() } label: { row }.buttonStyle(.plain)
                .accessibilityIdentifier("month-review-change-\(change.id)")
        }
    }

    private var row: some View {
            HStack(spacing: 12) {
                icon
                VStack(alignment: .leading, spacing: 2) {
                    Text(change.title).font(.custom("Figtree-Regular", size: 16, relativeTo: .body))
                        .foregroundColor(Pearl.ink).lineLimit(1)
                    Text(change.line).font(Nacre.footnote).foregroundColor(Pearl.muted)
                        .fixedSize(horizontal: false, vertical: true)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                APChevron()
            }
            .padding(.horizontal, 16).padding(.vertical, 10)
            .frame(minHeight: 64)
            .contentShape(Rectangle())
            .accessibilityElement(children: .combine)
    }
}

/// MR-03e: quiet bars where the figure goes, then the empty cards.
private struct MonthReviewLoading: View {
    let next: String

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            VStack(alignment: .leading, spacing: 10) {
                bar(0.46, 14)
                bar(0.58, 34)
                bar(0.40, 14)
                bar(1.0, 10).padding(.top, 8)
            }
            .padding(16)
            .frame(maxWidth: .infinity, alignment: .leading)
            .apCard()
            .padding(.top, 16)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("Loading your review")
            APSectionLabel(text: "Into \(next)").padding(.top, 24).padding(.bottom, 8)
            Color.clear.frame(height: 64).apCard()
            APSectionLabel(text: "What changed").padding(.top, 24).padding(.bottom, 8)
            Color.clear.frame(height: 192).apCard()
        }
    }

    private func bar(_ width: CGFloat, _ height: CGFloat) -> some View {
        GeometryReader { g in
            RoundedRectangle(cornerRadius: 7, style: .continuous).fill(APlus.trackSoft)
                .frame(width: g.size.width * width, height: height)
        }
        .frame(height: height)
    }
}

/// MR-03f: the pearl, "Couldn't load your review", "Check your connection.",
/// Try again.
private struct MonthReviewFailed: View {
    let retry: () -> Void

    var body: some View {
        VStack(spacing: 0) {
            PearlOrb(size: 56)
            Text("Couldn’t load your review")
                .font(.custom("Fraunces-SemiBold", size: 22, relativeTo: .title2)).foregroundColor(Pearl.ink)
                .multilineTextAlignment(.center)
                .padding(.top, 14)
            Text("Check your connection.").font(Nacre.subheadline).foregroundColor(Pearl.muted)
                .padding(.top, 4)
            Button("Try again", action: retry)
                .buttonStyle(PearlSecondaryButtonStyle())
                .padding(.top, 24)
                .accessibilityIdentifier("month-review-retry")
        }
        .frame(maxWidth: .infinity)
        .padding(.top, 60)
    }
}
