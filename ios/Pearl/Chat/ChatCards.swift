import SwiftUI

/// Confirming in the chat, one card at a time (PR-03, PR-Chat 2026-11-28;
/// before it note 1340:8893, G7-Tell): her words in a grey bubble, then the
/// exact Quick sort card (QuickSortParts.swift): Pearl's guess, "From what
/// you said.", Skip and Yes as Quick sort's circles, "1 of 2" in the
/// overline. The message field steps aside while she answers. Never
/// grouped, no Yes to all.
///
/// PC-05  a guess from what she told Pearl ("Pearl’s guess · 1 of 7")
/// PC-06  with "Maybe split with Jo and Sam?": opens Who was it with?
///        prefilled, never splits by itself; held, "Your choice · 2 of 7"
///
/// The Pearl tab only answers: every card here comes from her own words.
/// Trips and patterns Pearl found are asked in Quick sort and on Home.
///
/// This file's buttons are the only place a `UserTap` is made: the chat's one
/// way to change anything (ChatCore.swift; ios/tools/check_chat.py checks).
/// That includes Undo on the toast after Set it (G7-Confirm).
@MainActor
struct ChatDeckView: View {
    @EnvironmentObject private var app: AppModel
    @ObservedObject var engine: ChatEngine
    let deck: Deck

    /// Edits made on a card's page or in Who was it with?, held for its Yes
    /// (as Quick sort holds them, T-98s).
    @State private var drafts: [String: CardDraft] = [:]
    /// What was this? (T-96), from a tap on a told guess.
    @State private var asking: SortProposal?
    /// PC-06: Who was it with?, prefilled, for this card.
    @State private var splitting: SplitTarget?
    @State private var opening = false

    struct SplitTarget: Identifiable {
        let proposal: SortProposal
        let t: Transaction
        var id: String { proposal.id }
    }

    var body: some View {
        VStack(spacing: 0) {
            ScrollView {
                VStack(spacing: 0) {
                    if let said = deck.said, !said.isEmpty { ChatYou(text: said) }
                    card
                    if let error = engine.error { ChatErrorLine(text: error) }
                }
                .chatPage()
            }
            // PR-03 (qs.css `.qbtns.inchat`): Quick sort's Skip and Yes, 56 apart.
            HStack(spacing: 56) {
                QuickSortRoundButton(symbol: "forward", label: "Skip", filled: false, action: skip)
                    .accessibilityIdentifier("chat-skip")
                QuickSortRoundButton(symbol: "checkmark", label: "Yes", filled: true, action: yes)
                    .accessibilityHint(yesHint)
                    .accessibilityIdentifier("chat-yes")
            }
            .frame(maxWidth: .infinity)
            .disabled(engine.busy || deck.current == nil)
            .padding(.top, 8).padding(.bottom, 18)
        }
        .fullScreenCover(item: $asking) { s in
            if let item = s.item {
                GuessPage(actions: GuessActions(
                    ask: Ask(kind: .category, item: item), label: s.category, accounts: [], names: s.splitWith,
                    onYes: { _ in },
                    onSkip: {
                        asking = nil
                        Task { await engine.decide(.skip(.sort(s)), tap: UserTap("skip")) }
                    },
                    onAnswer: { answer in
                        // Held for the card's Yes, like every edit on its page.
                        asking = nil
                        drafts[s.id] = CardDraft(label: answer.heldLabel ?? s.category, answer: answer)
                    },
                    onDraft: { drafts[s.id] = $0 },
                    draft: drafts[s.id] ?? CardDraft()),
                          categories: app.categories)
            }
        }
        .sheet(item: $splitting) { target in
            // PC-06: Who was it with?, on the people Pearl suggests. Held for
            // the card: nothing is split until Yes.
            SplitSheet(t: target.t, api: app.api, recent: target.proposal.splitWith,
                       with: target.proposal.splitWith, startOnWho: true,
                       onHold: { body, _, mine in
                           let s = target.proposal
                           let held = CardSplit.held(body, mine: mine, total: target.t.splitBase)
                           let category = drafts[s.id]?.category ?? s.category
                           drafts[s.id] = CardDraft(label: held.label(category), category: drafts[s.id]?.category,
                                                    split: held)
                           splitting = nil
                       }) { _ in splitting = nil }
        }
    }

    // MARK: The card

    @ViewBuilder private var card: some View {
        if case .sort(let s)? = deck.current {
            sortCard(s)
                .contentShape(Rectangle())
                .onTapGesture { if s.item != nil { asking = s } }
                .accessibilityElement(children: .combine)
                .accessibilityAction(named: "Yes") { yes() }
                .accessibilityAction(named: "Skip") { skip() }
                .accessibilityAction(named: "What was this?") { if s.item != nil { asking = s } }
                .accessibilityIdentifier("chat-sort-card")
                .modifier(ChatRiseIn())
                .id(s.id)
        }
    }

    /// PC-05 / PC-06 on the Quick sort card (PR-03): "Pearl’s guess · 1 of
    /// 2", who, how much (counting up as it rises in), when and where,
    /// "Dining out?", "From what you said."; with a split held, "Dining out,
    /// split?" over "Split with Jo and Sam · your share $16.07. Skip forgets
    /// the split."
    private func sortCard(_ s: SortProposal) -> some View {
        let t = s.txn
        let draft = drafts[s.id]
        return QuickSortCardContent(
            over: deck.overline(choice: draft?.label != nil), name: t.name,
            amount: (t.inflow ? "+" : "\u{2212}") + Format.amount(t.shownAmount),
            amountTone: t.inflow ? Pearl.moneyIn : Pearl.moneyOut, countsUp: true,
            line: [Format.weekdayDay(t.date), t.accountName].compactMap { $0 }.filter { !$0.isEmpty }
                .joined(separator: " \u{00B7} "),
            question: "\(draft?.label ?? s.category)?") {
            // ask.css `.qcard .why`: the reason line, 15 muted, 8 under the question.
            Text(draft?.split.map { $0.note + ". Skip forgets the split." } ?? ChatWords.fromWhatYouSaid)
                .font(Nacre.subheadline).foregroundColor(Pearl.muted)
                .multilineTextAlignment(.center).lineLimit(3)
                .fixedSize(horizontal: false, vertical: true)
                .padding(.top, 8)
            if draft == nil, !s.splitWith.isEmpty, !t.inflow {
                // PC-06: who, as a suggestion; it opens Who was it with?, prefilled.
                Button { Task { await openSplit(s) } } label: {
                    Text(ChatWords.maybeSplit(s.splitWith))
                        .font(.custom("Figtree-SemiBold", size: 15, relativeTo: .subheadline))
                        .foregroundColor(Pearl.action)
                        .lineLimit(2).multilineTextAlignment(.center)
                        .padding(.horizontal, 14).frame(minHeight: 32)
                        .background(Capsule().fill(APlus.actionWash))
                        .padding(.vertical, 6)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .disabled(opening)
                .padding(.top, 6)
                .accessibilityHint("Opens Who was it with?. Nothing is split until you say Yes.")
            }
        }
        .modifier(QuickSortCardFace())
        .environment(\.quickSortCardHeight, nil)
        .padding(.top, 14)
    }

    private var yesHint: String {
        switch deck.current {
        case .sort(let s)?: return drafts[s.id]?.label.map { "Saves \($0), for this one." } ?? "Sorts it as \(s.category), for this one."
        case .plan?, nil: return ""
        }
    }

    // MARK: Her taps: the only way anything changes

    private func yes() {
        guard let card = deck.current, !engine.busy else { return }
        let decision: Decision
        if case .sort(let s) = card {
            decision = sortYes(s)
        } else {
            decision = .yes(card)
        }
        Task {
            let did = await engine.decide(decision, tap: UserTap("yes"))
            ChatToast.offer(did, decision, app: app, engine: engine)
        }
    }

    private func skip() {
        guard let card = deck.current, !engine.busy else { return }
        if case .sort(let s) = card { drafts[s.id] = nil }
        Task { await engine.decide(.skip(card), tap: UserTap("skip")) }
    }

    /// Yes on a told guess: the guess, or what she held on its page or in
    /// Who was it with?, sent the way that page sends it (one request, one Undo).
    private func sortYes(_ s: SortProposal) -> Decision {
        guard let d = drafts[s.id] else { return .yes(.sort(s)) }
        let api = app.api
        let category = d.category ?? s.category
        if let split = d.split {
            let answer = split.answer(s.txn.id, category: category)
            return .held(s, label: split.label(category)) { _ = try await answer.send(api) }
        }
        if let answer = d.answer {
            let a = answer.withAlways(d.always)
            return .held(s, label: d.label ?? category) { _ = try await a.send(api) }
        }
        if let name = d.category {
            let a = ReviewAnswer.mark(s.txn.id, ["case": "spending", "category": name, "remember": d.always ?? false])
            return .held(s, label: name) { _ = try await a.send(api) }
        }
        return .yes(.sort(s))
    }

    private func openSplit(_ s: SortProposal) async {
        guard !opening else { return }
        opening = true
        defer { opening = false }
        do {
            let t: Transaction = try await app.api.get("api/transactions/\(s.txn.id)")
            splitting = SplitTarget(proposal: s, t: t)
            engine.error = nil
        } catch {
            engine.error = app.handle(error)
        }
    }
}

/// PR-Chat's delight: the card rises into place. With Reduce Motion it is
/// simply there.
private struct ChatRiseIn: ViewModifier {
    @Environment(\.accessibilityReduceMotion) private var still
    @State private var risen = false

    func body(content: Content) -> some View {
        content
            .offset(y: risen || still ? 0 : 36)
            .opacity(risen || still ? 1 : 0)
            .onAppear {
                guard !still else { return }
                withAnimation(.spring(response: 0.45, dampingFraction: 0.82)) { risen = true }
            }
    }
}

/// PC-12's Set it and Not now (G7-Confirm), under the plan's card. Set it is
/// the plan's only way in; Not now sends nothing ("Okay, nothing changed.").
@MainActor
struct ChatPlanButtons: View {
    @EnvironmentObject private var app: AppModel
    @ObservedObject var engine: ChatEngine
    let plan: PlanProposal

    var body: some View {
        VStack(spacing: 12) {
            Button("Set it") {
                Task {
                    let decision = Decision.yes(.plan(plan))
                    let did = await engine.decide(decision, tap: UserTap("set-it"))
                    ChatToast.offer(did, decision, app: app, engine: engine)
                }
            }
            .buttonStyle(APPrimaryButtonStyle(busy: engine.busy))
            .accessibilityIdentifier("chat-set-it")
            Button("Not now") { Task { await engine.decide(.skip(.plan(plan)), tap: UserTap("not-now")) } }
                .buttonStyle(APSecondaryButtonStyle())
                .accessibilityIdentifier("chat-not-now")
        }
        .disabled(engine.busy)
        .padding(.top, 18)
    }
}

/// G7-Confirm (NEW, approved 2026-11-18): after Set it, the ink toast with
/// Undo, the same as everywhere ("Dining out plan set"). Its Undo is her
/// tap, so it's made here.
@MainActor
enum ChatToast {
    static func offer(_ did: Performed?, _ decision: Decision, app: AppModel, engine: ChatEngine) {
        guard let did = did, let u = ChatEngine.undo(for: did, decision) else { return }
        app.say(u.toast) { try await engine.undo(u, tap: UserTap("undo")) }
    }
}
