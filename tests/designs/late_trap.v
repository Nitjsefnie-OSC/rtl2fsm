// A request that is illegal sends the machine to TRAP from every state, in
// an "if" behind the one of the reset: the last assignment wins, so its
// condition has to exclude the reset. The reset is still "rst_n", and TRAP
// is entered on "req && !legal" from any state.
module late_trap (
    input        clk,
    input        rst_n,
    input        req,
    input        legal,
    input        done,
    output       busy,
    output       trap
);
    localparam [1:0] TRAP = 2'd0, IDLE = 2'd1, RUN = 2'd2;

    reg [1:0] state;

    assign busy = state == RUN;
    assign trap = state == TRAP;

    always @(posedge clk) begin
        if (!rst_n)
            state <= IDLE;
        else
            case (state)
                IDLE: if (req) state <= RUN;
                RUN: if (done) state <= IDLE;
                default: state <= TRAP;
            endcase
        if (rst_n && req && !legal)
            state <= TRAP;
    end
endmodule
