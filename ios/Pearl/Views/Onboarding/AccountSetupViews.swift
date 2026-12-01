import SwiftUI
import UIKit

// Account setup (Pearl iOS Handoff File, Proposals › "Account setup"
// 1380:75770, note 1380:76572; THL-120, THL-172, THL-300, THL-294, THL-304,
// THL-305; approved by the product owner 2026-11-15), and Your accounts v2
// (Proposals › "Your accounts v2" 1415:6440, note 1415:88764; approved
// 2026-11-16):
//
// AS-01 v2 1415:87857 / 1415:88299  Your accounts, grouped: Everyday
//       (chequing and cards), Savings & borrowing, Not in your budget.
//       AS-01r (Pearl redesign › Sign-in & set-up › G5-SetupShort; THL-312,
//       product owner 2026-11-30): in each group the bank once, as a small
//       label, then each account on one line, just the product ("Cash",
//       "Credit card"), its tag at the end (Joint · 50%, Anchor). Not in
//       your budget is one row per bank, "Wealthsimple · 8 accounts", with
//       no list, no expand and no chevron.
//       "These look right" ends the list and scrolls with it; it finishes
//       the step, changed or not (decision 2). Part 3 of setup, and Set
//       Pearl up again's "Check your accounts" after Start over.
//       LT-04 1425:7857 / 1425:8059 (Less text, TEXT-01): the lead is "Check
//       what counts and what you share."; no footer over the button.
// AS-02 1380:76064 / 1380:76106  One account, every option on one page:
//       Include in my budget, Shared with someone (inline: who, O-09cr's
//       picker, and how purchases split), Part of my Anchor (savings only),
//       Nickname. Nothing is saved until Save. v2: the header shows the same
//       kind icon and short name as AS-01's row.
//
// They replace O-09b, O-09b2, O-09c and SU-02 ("Which accounts do you
// share?") and Set Pearl up again's two account items. Accounts › AM-02 and
// AM-04 stay as they are; AS-02 sends the same settings to the same
// endpoint (PUT api/accounts/<id>/settings).

enum AccountSetupWords {
    /// Counts toward Allowance: an investment never does (AS-02 greys it).
    static func counts(_ a: AccountsOverview.Account) -> Bool {
        a.kind != "investment" && (a.counted ?? true)
    }

    /// The server's short name (finance/account_names.py).
    static func name(_ a: AccountsOverview.Account) -> String { a.shortName ?? a.name }

    /// The library Category icon for the kind (1415:87857): cash for
    /// chequing, card, saved for savings and investing, rent for a mortgage
    /// or loan.
    static func symbol(_ a: AccountsOverview.Account) -> String {
        switch a.kind {
        case "card": return "creditcard"
        case "savings", "investment": return "lifepreserver"
        case "loan": return "house"
        default: return "banknote"
        }
    }

    /// AM-01's tags, only where the account differs from the default.
    static func tags(_ a: AccountsOverview.Account) -> [StatusPill] {
        var out: [StatusPill] = []
        if a.joint == true {
            out.append(StatusPill(text: a.jointShare.map { "Joint · \(Int($0.rounded()))%" } ?? "Joint", tone: .joint))
        }
        if a.anchor == true { out.append(StatusPill(text: "Anchor", tone: .anchor)) }
        return out
    }

    /// "7 in your budget · 1 shared · 3 not counted".
    static func summary(_ accounts: [AccountsOverview.Account]) -> String {
        let counted = accounts.filter(counts).count
        let shared = accounts.filter { $0.joint == true }.count
        return "\(counted) in your budget · \(shared) shared · \(accounts.count - counted) not counted"
    }

    /// VoiceOver (note 1415:88764): "TD Preferred Chequing, anchor account,
    /// in your budget"; "Scotia Preferred Package, joint, your share 50
    /// percent, in your budget".
    static func spoken(_ a: AccountsOverview.Account) -> String {
        var parts = [name(a)]
        if a.joint == true {
            parts.append("joint")
            if let s = a.jointShare { parts.append("your share \(Int(s.rounded())) percent") }
        }
        if a.anchor == true { parts.append("anchor account") }
        parts.append(counts(a) ? "in your budget" : "not in your budget")
        return parts.joined(separator: ", ")
    }

    /// The bank a row sits under: the server's short bank ("Wealthsimple"),
    /// or, with none, the account's own short name.
    static func bank(_ a: AccountsOverview.Account) -> String {
        (a.shortBank ?? "").isEmpty ? name(a) : a.shortBank!
    }

    /// AS-01r (G5-SetupShort; THL-312): the row is just the product
    /// ("Cash", "Credit card"), with ••last4 only where two at one bank read
    /// the same (the server adds them).
    static func product(_ a: AccountsOverview.Account) -> String {
        (a.shortProduct ?? "").isEmpty ? name(a) : a.shortProduct!
    }

    /// One bank and its accounts, in the order the server lists them.
    struct BankGroup: Identifiable {
        let bank: String
        let accounts: [AccountsOverview.Account]
        var id: String { bank }
    }

    /// AS-01r: each bank once, its accounts under it.
    static func byBank(_ accounts: [AccountsOverview.Account]) -> [BankGroup] {
        var order: [String] = []
        var groups: [String: [AccountsOverview.Account]] = [:]
        for a in accounts {
            let key = bank(a)
            if groups[key] == nil { order.append(key) }
            groups[key, default: []].append(a)
        }
        return order.map { BankGroup(bank: $0, accounts: groups[$0] ?? []) }
    }

    /// Not in your budget (product owner, 2026-11-30): "Wealthsimple · 8
    /// accounts", "Tangerine · 1 account"; no names, no list, no expand.
    static func count(_ n: Int) -> String { "\(n) account\(n == 1 ? "" : "s")" }
}

// MARK: - AS-01 Your accounts

@MainActor
struct AccountSetupView: View {
    @EnvironmentObject private var app: AppModel
    @Environment(\.dismiss) private var dismiss
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Binding var path: [SetupRoute]
    /// Set Pearl up again's "Check your accounts" (AS-04): the same page,
    /// without setup's progress, ending back where she came from.
    var onDone: (() async -> Void)? = nil
    @State private var accounts: [AccountsOverview.Account] = []
    @State private var opened = false
    @State private var busy = false
    @State private var error: String?

    private var everyday: [AccountsOverview.Account] {
        accounts.filter { AccountSetupWords.counts($0) && $0.kind != "savings" && $0.kind != "loan" }
    }
    private var savings: [AccountsOverview.Account] {
        accounts.filter { AccountSetupWords.counts($0) && ($0.kind == "savings" || $0.kind == "loan") }
    }
    private var leftOut: [AccountsOverview.Account] { accounts.filter { !AccountSetupWords.counts($0) } }

    var body: some View {
        // G5-Setup AS-04: part 3 (the one strip), the title and its lead,
        // Everyday, Savings and borrowing, Not in your budget, then "These
        // look right" at the end of the list.
        OnbScreen(part: onDone == nil ? 3 : nil, partName: "Your money") {
            OnbTitle(title: "Your accounts", line: "Check what counts and what you share.")
            if !accounts.isEmpty {
                group("Everyday", everyday)
                group("Savings and borrowing", savings)
                leftOutGroup
            }
            if let error = error { APErrorLine(text: error) }
            // At the end of the list, scrolling with it: it never covers a row.
            OnbPrimary(title: "These look right", busy: busy) { Task { await finish() } }
                .padding(.top, 12)
        } actions: {
            EmptyView()
        }
        // Again on the way back from AS-02, so each row says what was saved.
        .onAppear {
            opened = false
            Task { await load() }
        }
    }

    /// AS-01r (G5-SetupShort): the bank once, as a small label at the top of
    /// its accounts in the card, then each account on one line.
    @ViewBuilder
    private func group(_ title: String, _ rows: [AccountsOverview.Account]) -> some View {
        if !rows.isEmpty {
            ProfileSection(title)
            APCard {
                ForEach(Array(AccountSetupWords.byBank(rows).enumerated()), id: \.element.id) { g, group in
                    BankLabel(text: group.bank, first: g == 0)
                    ForEach(Array(group.accounts.enumerated()), id: \.element.id) { i, a in
                        if i > 0 { APSeparator(afterFace: false) }
                        link(a)
                    }
                }
            }
        }
    }

    /// Not in your budget (product owner, 2026-11-30): one row per bank,
    /// "Wealthsimple · 8 accounts". No names, no list, no expand, no
    /// chevron: the row does nothing here.
    @ViewBuilder
    private var leftOutGroup: some View {
        let groups = AccountSetupWords.byBank(leftOut)
        if !groups.isEmpty {
            ProfileSection("Not in your budget")
            APCard {
                ForEach(Array(groups.enumerated()), id: \.element.id) { i, group in
                    if i > 0 { APSeparator(afterFace: false) }
                    AccountKindRow(symbol: AccountSetupWords.symbol(group.accounts[0]), title: group.bank,
                                   count: AccountSetupWords.count(group.accounts.count), chevron: false)
                        .accessibilityLabel("\(group.bank), \(AccountSetupWords.count(group.accounts.count)), not in your budget")
                }
            }
        }
    }

    private func link(_ a: AccountsOverview.Account) -> some View {
        NavigationLink {
            AccountSetupPage(account: a) { await load() }
        } label: {
            AccountKindRow(symbol: AccountSetupWords.symbol(a), title: AccountSetupWords.product(a),
                           tags: AccountSetupWords.tags(a))
        }
        .buttonStyle(.plain)
        .accessibilityLabel(AccountSetupWords.spoken(a))
    }

    private func load() async {
        do {
            let overview: AccountsOverview = try await app.api.get("api/accounts/overview")
            accounts = overview.linked
            error = nil
        } catch {
            self.error = app.handle(error)
        }
    }

    /// Decision 2: done, even with nothing changed. In setup the third
    /// shell opens first (350 ms spring, a fade with Reduce Motion) with a
    /// success haptic (note 1415:88764).
    private func finish() async {
        UINotificationFeedbackGenerator().notificationOccurred(.success)
        if let onDone = onDone {
            busy = true
            await onDone()
            busy = false
            dismiss()
        } else {
            withAnimation(reduceMotion ? .easeInOut(duration: 0.35) : .spring(response: 0.35, dampingFraction: 0.6)) {
                opened = true
            }
            try? await Task.sleep(nanoseconds: 350_000_000)
            path.append(.payBills)
        }
    }
}

/// AS-01r's bank label (G5-SetupShort `.bankhd`): 13/600 muted, 14 above,
/// 16 in; after the first, a line above it and 4 more.
struct BankLabel: View {
    let text: String
    var first = true

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            if !first {
                Rectangle().fill(APlus.separator).frame(height: 0.5).padding(.top, 4)
            }
            Text(text)
                .font(.custom("Figtree-SemiBold", size: 13, relativeTo: .footnote))
                .foregroundColor(Pearl.muted)
                .padding(.horizontal, 16).padding(.top, 14)
                .accessibilityAddTraits(.isHeader)
        }
    }
}

/// AS-01r's row (G5-SetupShort `.row.slim`): the kind's 32 pt icon, the
/// product on one line, its tags at the row's end (Joint · 50%, Anchor),
/// the chevron; 52 high. A bank left out of the budget reads "Wealthsimple
/// · 8 accounts" with the count in muted, and no chevron.
struct AccountKindRow: View {
    let symbol: String
    let title: String
    var count: String? = nil
    var tags: [StatusPill] = []
    var chevron = true

    var body: some View {
        HStack(spacing: 12) {
            KindAvatar(symbol: symbol, size: 32)
            (Text(title).foregroundColor(Pearl.ink)
                + Text(count.map { " \u{00B7} \($0)" } ?? "").font(Nacre.subheadline).foregroundColor(Pearl.muted))
                .font(Nacre.body)
                .lineLimit(1).truncationMode(.tail)
                .frame(maxWidth: .infinity, alignment: .leading)
            ForEach(Array(tags.enumerated()), id: \.offset) { _, t in
                StatusPill(text: t.text, tone: t.tone, small: true)
            }
            if chevron { APChevron() }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 8)
        .frame(minHeight: 52)
        .contentShape(Rectangle())
        .accessibilityElement(children: .combine)
    }
}

/// The circle that says what kind of account it is (1415:87991): a
/// Category icon in action rose on glass, with the shell-pink edge.
struct KindAvatar: View {
    let symbol: String
    var size: CGFloat = 36

    var body: some View {
        IconBubble(symbol: symbol, size: size)
    }
}


// MARK: - AS-02 One account

@MainActor
struct AccountSetupPage: View {
    @EnvironmentObject private var app: AppModel
    @Environment(\.dismiss) private var dismiss
    @State var account: AccountsOverview.Account
    /// AS-01 reads the accounts again.
    let saved: () async -> Void

    /// HOW PURCHASES SPLIT: 50/50, her share, or every purchase hers until
    /// she marks one (joint_share "auto", finance/joint.py).
    enum Split: Hashable { case half, share, mine }

    @State private var counted = true
    @State private var shared = false
    @State private var anchor = false
    @State private var nickname = ""
    @State private var people: [String] = []
    @State private var split: Split = .half
    @State private var shareText = ""
    @State private var picking = false
    @State private var naming = false
    @State private var nameDraft = ""
    /// AM-21j / AM-08n: the server's needs_confirm, and what to send again.
    @State private var asking: Asking?
    @State private var busy = false
    @State private var error: String?
    @State private var started = false

    struct Asking: Identifiable {
        let body: [String: Any]
        let share: Double?
        let changes: [JointChange]
        let id = UUID()
    }

    private var isInvestment: Bool { account.kind == "investment" }
    private var enteredShare: Double? {
        Double(shareText.replacingOccurrences(of: "%", with: "").trimmingCharacters(in: .whitespaces))
    }
    private var shareIsValid: Bool { enteredShare.map { $0 >= 1 && $0 <= 99 } ?? false }

    /// The share to save: 50, hers, or nil for "Each purchase: mine unless I say".
    private var wantedShare: Double? {
        switch split {
        case .half: return 50
        case .share: return enteredShare
        case .mine: return nil
        }
    }

    var body: some View {
        // G5-Setup AS-02: the kind and name, the switches with their lines,
        // who it's shared with, how purchases split, the Nickname, Save.
        ProfilePage {
            hero
            settings
            if shared && !isInvestment { splitPart }
            APCard {
                Button { nameDraft = nickname; naming = true } label: {
                    APKeyValueRow(key: "Nickname", value: nickname.isEmpty ? "Add" : nickname, link: nickname.isEmpty)
                }
                .buttonStyle(.plain)
                .disabled(busy)
            }
            .padding(.top, 4)
            if let error = error { APErrorLine(text: error).padding(.top, 4) }
        } bottom: {
            OnbPrimary(title: "Save", busy: busy, enabled: !(shared && split == .share && !shareIsValid)) {
                Task { await save() }
            }
        }
        .onAppear {
            // Once: coming back from the picker or the nickname sheet keeps
            // what she has changed on the page.
            guard !started else { return }
            started = true
            fill()
        }
        .sheet(isPresented: $picking) {
            // AM-08p from setup (O-09cr): the same picker. Nothing saves until Save.
            PeoplePicker(api: app.api, overline: "\(account.name) · Joint", title: "Shared with",
                         sub: "Up to six. Only you see this.", already: people, limit: 6, joint: true,
                         onClose: { picking = false }) { picked in
                people = Array((people + picked.filter { !people.contains($0) }).prefix(6))
                picking = false
            }
        }
        .sheet(isPresented: $naming) {
            // AM-09n's sheet. The name is kept on the page until Save.
            PearlConfirmSheet(overline: [account.name, (account.mask ?? "").isEmpty ? nil : "••\(account.mask!)"]
                                .compactMap { $0 }.joined(separator: " "),
                              title: "Nickname", message: "A name you’ll recognise. It shows everywhere in Pearl.",
                              field: .init(label: "Nickname", prompt: account.name, identifier: "nickname"),
                              text: $nameDraft, primary: "Save",
                              onClose: { naming = false }) {
                nickname = nameDraft.trimmingCharacters(in: .whitespacesAndNewlines)
                naming = false
            }
        }
        .sheet(item: $asking) { a in
            JointChangeSheet(accountName: account.name, share: a.share, was: account.jointShare,
                             holders: account.jointPeople ?? [], changes: a.changes,
                             onClose: { asking = nil }) {
                var body = a.body
                body["confirm"] = true
                _ = try await put(body)
                asking = nil
                await saveRest()
            }
        }
    }

    // MARK: Parts

    /// AS-02's hero: the kind's icon and the short name, as on AS-01 v2's
    /// row (note 1415:88764), then the balance and the account's pill, as
    /// on AM-08.
    private var hero: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 12) {
                KindAvatar(symbol: AccountSetupWords.symbol(account))
                Text(AccountSetupWords.name(account)).font(Pearl.heading(26, relativeTo: .title))
                    .foregroundColor(Pearl.ink)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityAddTraits(.isHeader)
            }
            Text([account.balance.map { Format.amount(abs($0)) }, (account.mask ?? "").isEmpty ? nil : "••\(account.mask!)"]
                .compactMap { $0 }.joined(separator: " \u{00B7} "))
                .font(Nacre.subheadline).foregroundColor(Pearl.muted)
                .padding(.leading, 48)
        }
        .padding(.horizontal, 4)
        .accessibilityElement(children: .combine)
    }

    /// Include in my budget, Shared with someone (and who), Part of my Anchor.
    private var settings: some View {
        APCard {
            APToggleRow(title: "Include in my budget",
                        sub: isInvestment ? "Spending doesn\u{2019}t happen from an investment account."
                            : "Counts toward your Allowance",
                        isOn: $counted)
                .disabled(isInvestment || busy)
            if !isInvestment {
                APSeparator(afterFace: false)
                APToggleRow(title: "Shared with someone", sub: "Only your share counts",
                            isOn: Binding(get: { shared }, set: { v in withAnimation { shared = v } }))
                    .disabled(busy)
                if shared {
                    APSeparator(afterFace: false)
                    // O-09cr: who, picked, not typed.
                    Button { picking = true } label: {
                        APKeyValueRow(key: "Shared with", value: people.isEmpty ? "Add" : people.joined(separator: " and "),
                                      link: people.isEmpty, chevron: true)
                    }
                    .buttonStyle(.plain)
                    .disabled(busy)
                    .accessibilityHint("Opens the people you\u{2019}ve split with and your contacts")
                }
            }
            if account.canAnchor == true {
                APSeparator(afterFace: false)
                APToggleRow(title: "Part of my Anchor", sub: "Savings accounts only", isOn: $anchor)
                    .disabled(busy)
            }
        }
        .padding(.top, 12)
    }

    /// HOW PURCHASES SPLIT, and her share in a well when it's her own.
    @ViewBuilder
    private var splitPart: some View {
        ProfileSection("How purchases split")
        APCard {
            APChoiceRow(title: "Half each", sub: "50/50", selected: split == .half) { split = .half }
            APSeparator(afterFace: false)
            APChoiceRow(title: "A different share", selected: split == .share) {
                if split != .share && shareText.isEmpty { shareText = "50" }
                split = .share
            }
            APSeparator(afterFace: false)
            APChoiceRow(title: "Each purchase", sub: "Mine unless I say", selected: split == .mine) { split = .mine }
        }
        if split == .share {
            ShareWell(text: $shareText).padding(.top, 6)
        }
    }

    private func fill() {
        counted = account.counted ?? true
        shared = account.joint == true
        anchor = account.anchor == true
        nickname = account.nickname ?? ""
        people = account.jointPeople ?? []
        switch (account.joint == true, account.jointShare) {
        case (true, nil): split = .mine
        case (_, let s?) where s != 50:
            split = .share
            shareText = s == s.rounded() ? "\(Int(s))" : "\(s)"
        default: split = .half
        }
    }

    // MARK: Saving

    /// Who shares it and how purchases split first, since a change there can
    /// ask first (AM-21j, AM-08n); then the rest.
    private func save() async {
        error = nil
        var joint: [String: Any] = [:]
        let wasJoint = account.joint == true
        if shared && !isInvestment {
            if !wasJoint || wantedShare != account.jointShare {
                // "auto": joint, every purchase hers until she marks one.
                joint["joint_share"] = wantedShare.map { $0 as Any } ?? "auto"
            }
            if people != (account.jointPeople ?? []) { joint["joint_people"] = people }
        } else if wasJoint {
            joint["joint_share"] = NSNull()
        }
        if !joint.isEmpty {
            busy = true
            let reply: JointReply?
            do {
                reply = try await put(joint)
            } catch {
                busy = false
                self.error = words(error)
                return
            }
            busy = false
            if reply?.needsConfirm == true {
                // AM-21j shows "Each purchase: mine unless I say" as all of each purchase.
                asking = Asking(body: joint, share: shared ? (wantedShare ?? 100) : nil,
                                changes: reply?.changes ?? [])
                return
            }
        }
        await saveRest()
    }

    /// Include in my budget, Part of my Anchor and Nickname, then back to AS-01.
    private func saveRest() async {
        var rest: [String: Any] = [:]
        if !isInvestment && counted != (account.counted ?? true) { rest["counted"] = counted }
        if anchor != (account.anchor == true) { rest["anchor"] = anchor }
        if nickname != (account.nickname ?? "") { rest["nickname"] = nickname }
        if !rest.isEmpty {
            busy = true
            defer { busy = false }
            do {
                _ = try await put(rest)
            } catch {
                self.error = words(error)
                return
            }
        }
        app.changed()
        await saved()
        dismiss()
    }

    /// The server's own words for a refusal on the page.
    private func words(_ error: Error) -> String? {
        (error as? SplitMenuError)?.words ?? app.handle(error)
    }

    /// The PUT; a server refusal comes back in its own words, for a sheet.
    private func put(_ body: [String: Any]) async throws -> JointReply? {
        do {
            let reply: JointReply = try await app.api.put("api/accounts/\(account.id)/settings", body)
            if let a = reply.account { account = a }
            return reply
        } catch let e as APIError {
            if case .server = e { throw SplitMenuError(words: e.localizedDescription) }
            throw e
        }
    }
}

/// "Your share  60 %" as a visible well (G5-Setup), the decimal pad.
struct ShareWell: View {
    @Binding var text: String
    @FocusState private var focused: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("Your share").font(Nacre.footnote).foregroundColor(Pearl.muted).padding(.horizontal, 4)
            HStack {
                TextField("", text: $text, prompt: Text("50").foregroundColor(Pearl.muted))
                    .keyboardType(.decimalPad)
                    .font(Nacre.body).foregroundColor(Pearl.ink).tint(Pearl.action)
                    .focused($focused)
                    .accessibilityLabel("Your share, percent")
                Text("%").font(Nacre.body).foregroundColor(Pearl.muted).accessibilityHidden(true)
            }
            .padding(.horizontal, 14)
            .frame(minHeight: 44)
            .wellStyle(focused: focused)
            .contentShape(Rectangle())
            .onTapGesture { focused = true }
        }
    }
}
